package com.classdash

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import okhttp3.Call
import okhttp3.Callback
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.asRequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.util.concurrent.TimeUnit

class ApiResult(val code: Int, val body: String?, val error: String?) {
    val ok: Boolean get() = error == null && code in 200..299
}

/** 看板 HTTP 客户端：地址、令牌、AI 会话都存在本机 SharedPreferences。 */
class Api(context: Context) {

    private val prefs = context.getSharedPreferences("classdash", Context.MODE_PRIVATE)
    private val jsonType = "application/json; charset=utf-8".toMediaType()
    private val client = OkHttpClient.Builder()
        .connectTimeout(8, TimeUnit.SECONDS)
        .writeTimeout(30, TimeUnit.SECONDS)
        .readTimeout(120, TimeUnit.SECONDS)
        .build()

    var baseUrl: String
        get() = prefs.getString(KEY_URL, DEFAULT_URL) ?: DEFAULT_URL
        set(value) = prefs.edit().putString(KEY_URL, value).apply()

    /** 远程访问验证开启后才需要；未开启时为空。 */
    var token: String
        get() = prefs.getString(KEY_TOKEN, "") ?: ""
        set(value) = prefs.edit().putString(KEY_TOKEN, value).apply()

    /** AI 指令会话 ID：保留则接续上下文，清空即开新对话。 */
    var sessionId: String
        get() = prefs.getString(KEY_SESSION, "") ?: ""
        set(value) = prefs.edit().putString(KEY_SESSION, value).apply()

    var username: String
        get() = prefs.getString(KEY_USER, "") ?: ""
        set(value) = prefs.edit().putString(KEY_USER, value).apply()

    /** DeepSeek API Key：配置后语音识别在手表本地直连 DeepSeek，不经过桌面端。 */
    var deepseekKey: String
        get() = prefs.getString(KEY_DS_KEY, "") ?: ""
        set(value) = prefs.edit().putString(KEY_DS_KEY, value).apply()

    /**
     * 发起请求。[cb] 在 OkHttp 工作线程回调，调用方需自行切回主线程。
     * body 为空时仍按 JSON 发送空串；GET / DELETE 不带请求体。
     */
    fun call(method: String, path: String, body: JSONObject? = null, cb: (ApiResult) -> Unit) {
        val url = baseUrl.trimEnd('/') + path
        val request = try {
            val builder = Request.Builder().url(url)
            if (token.isNotEmpty()) builder.header("Authorization", "Bearer $token")
            when (method.uppercase()) {
                "GET" -> builder.get()
                "DELETE" -> builder.delete()
                else -> builder.method(
                    method.uppercase(),
                    (body?.toString() ?: "").toRequestBody(jsonType),
                )
            }
            builder.build()
        } catch (e: Exception) {
            cb(ApiResult(0, null, e.message ?: "服务器地址无效"))
            return
        }
        client.newCall(request).enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) {
                cb(ApiResult(0, null, e.message ?: "网络不可达"))
            }

            override fun onResponse(call: Call, response: Response) {
                response.use { r ->
                    cb(ApiResult(r.code, r.body?.string(), null))
                }
            }
        })
    }

    /** 上传 WAV 录音到桌面端，由桌面端调用 DeepSeek ASR（手表未配 Key 时兜底）。 */
    fun uploadAudio(file: File, cb: (ApiResult) -> Unit) {
        val url = baseUrl.trimEnd('/') + "/api/ai/asr"
        postAudio(url, file, if (token.isEmpty()) null else token, cb)
    }

    /** 手表本地直连 DeepSeek ASR；返回体与桌面端 /api/ai/asr 一致。 */
    fun transcribeLocally(file: File, cb: (ApiResult) -> Unit) {
        val key = deepseekKey.trim()
        if (key.isEmpty()) {
            cb(ApiResult(0, null, "未配置 DeepSeek Key"))
            return
        }
        postAudio(DEEPSEEK_ASR_URL, file, key, cb)
    }

    private fun postAudio(url: String, file: File, bearer: String?, cb: (ApiResult) -> Unit) {
        val request = try {
            val body = MultipartBody.Builder()
                .setType(MultipartBody.FORM)
                .addFormDataPart("file", file.name, file.asRequestBody("audio/wav".toMediaType()))
                .build()
            val builder = Request.Builder().url(url).post(body)
            if (!bearer.isNullOrEmpty()) builder.header("Authorization", "Bearer $bearer")
            builder.build()
        } catch (e: Exception) {
            cb(ApiResult(0, null, e.message ?: "服务器地址无效"))
            return
        }
        client.newCall(request).enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) {
                cb(ApiResult(0, null, e.message ?: "网络不可达"))
            }

            override fun onResponse(call: Call, response: Response) {
                response.use { r ->
                    cb(ApiResult(r.code, r.body?.string(), null))
                }
            }
        })
    }

    /**
     * 下载附件图片并解码为 Bitmap（带 Authorization 头）。
     * 按最长边约 [MAX_IMAGE_DIM] 下采样，兼顾缩放清晰度与内存。
     * [cb] 在 OkHttp 工作线程回调，调用方需自行切回主线程。
     */
    fun fetchImage(path: String, cb: (Bitmap?) -> Unit) {
        val url = baseUrl.trimEnd('/') + path
        val request = try {
            val builder = Request.Builder().url(url)
            if (token.isNotEmpty()) builder.header("Authorization", "Bearer $token")
            builder.get().build()
        } catch (e: Exception) {
            cb(null)
            return
        }
        client.newCall(request).enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) {
                cb(null)
            }

            override fun onResponse(call: Call, response: Response) {
                response.use { r ->
                    val bytes = if (r.isSuccessful) r.body?.bytes() else null
                    cb(bytes?.let { decodeScaled(it) })
                }
            }
        })
    }

    private fun decodeScaled(bytes: ByteArray): Bitmap? {
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeByteArray(bytes, 0, bytes.size, bounds)
        var sample = 1
        val maxDim = maxOf(bounds.outWidth, bounds.outHeight)
        while (maxDim / sample > MAX_IMAGE_DIM) sample *= 2
        val opts = BitmapFactory.Options().apply { inSampleSize = sample }
        return BitmapFactory.decodeByteArray(bytes, 0, bytes.size, opts)
    }

    companion object {
        /** 模拟器访问宿主机；真机在设置里改成电脑的局域网 IP。 */
        const val DEFAULT_URL = "http://10.0.2.2:8765"
        private const val DEEPSEEK_ASR_URL = "https://api.deepseek.com/v1/tools/asr"
        private const val MAX_IMAGE_DIM = 1600
        private const val KEY_URL = "base_url"
        private const val KEY_TOKEN = "token"
        private const val KEY_SESSION = "ai_session"
        private const val KEY_USER = "username"
        private const val KEY_DS_KEY = "deepseek_key"
    }
}
