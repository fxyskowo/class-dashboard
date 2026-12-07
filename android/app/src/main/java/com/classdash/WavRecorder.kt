package com.classdash

import android.content.Context
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import java.io.File
import java.io.FileOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder

/**
 * 手表麦克风录音：16 kHz 单声道 16-bit PCM，停止后补 WAV 头。
 * DeepSeek ASR 只收 WAV/Ogg Opus，且限制 120 秒、8 MiB。
 */
class WavRecorder(context: Context) {

    private val cacheDir = context.cacheDir
    private var record: AudioRecord? = null
    private var thread: Thread? = null
    private var pcmFile: File? = null

    @Volatile
    private var running = false

    val isRecording: Boolean get() = running

    @Synchronized
    fun start(): Boolean {
        if (running) return true
        val minBuf = AudioRecord.getMinBufferSize(SAMPLE_RATE, CHANNEL, ENCODING)
        if (minBuf <= 0) return false
        val bufSize = maxOf(minBuf, SAMPLE_RATE / 2 * 2)
        val r = try {
            AudioRecord(
                MediaRecorder.AudioSource.MIC,
                SAMPLE_RATE,
                CHANNEL,
                ENCODING,
                bufSize,
            )
        } catch (e: Exception) {
            return false
        }
        if (r.state != AudioRecord.STATE_INITIALIZED) {
            r.release()
            return false
        }
        val pcm = File.createTempFile("voice_", ".pcm", cacheDir)
        running = true
        record = r
        pcmFile = pcm
        try {
            r.startRecording()
        } catch (e: Exception) {
            running = false
            r.release()
            record = null
            pcm.delete()
            pcmFile = null
            return false
        }
        thread = Thread {
            try {
                FileOutputStream(pcm).use { out ->
                    val buf = ByteArray(bufSize)
                    var total = 0
                    while (running && total < MAX_PCM_BYTES) {
                        val n = r.read(buf, 0, minOf(buf.size, MAX_PCM_BYTES - total))
                        if (n > 0) {
                            out.write(buf, 0, n)
                            total += n
                        } else if (n < 0) {
                            break
                        }
                    }
                }
            } catch (_: Exception) {
                // stop() 负责收尾；这里失败时仍返回已有 PCM
            }
        }.also { it.start() }
        return true
    }

    /** 停止并返回 WAV 文件；录音过短或失败返回 null。 */
    @Synchronized
    fun stop(): File? {
        if (!running) return null
        running = false
        try {
            record?.stop()
        } catch (_: Exception) {
        }
        try {
            thread?.join(1500)
        } catch (_: InterruptedException) {
        }
        try {
            record?.release()
        } catch (_: Exception) {
        }
        record = null
        thread = null
        val pcm = pcmFile ?: return null
        pcmFile = null
        if (pcm.length() < MIN_PCM_BYTES) {
            pcm.delete()
            return null
        }
        val wav = File.createTempFile("voice_", ".wav", cacheDir)
        return try {
            writeWav(pcm, wav)
            pcm.delete()
            wav
        } catch (e: Exception) {
            pcm.delete()
            wav.delete()
            null
        }
    }

    fun cancel() {
        stop()?.delete()
    }

    private fun writeWav(pcm: File, wav: File) {
        val dataSize = pcm.length().toInt()
        val byteRate = SAMPLE_RATE * CHANNELS * 2
        val header = ByteBuffer.allocate(44).order(ByteOrder.LITTLE_ENDIAN)
        header.put("RIFF".toByteArray(Charsets.US_ASCII))
        header.putInt(36 + dataSize)
        header.put("WAVE".toByteArray(Charsets.US_ASCII))
        header.put("fmt ".toByteArray(Charsets.US_ASCII))
        header.putInt(16)
        header.putShort(1.toShort())              // PCM
        header.putShort(CHANNELS.toShort())
        header.putInt(SAMPLE_RATE)
        header.putInt(byteRate)
        header.putShort((CHANNELS * 2).toShort()) // block align
        header.putShort(16.toShort())             // bits per sample
        header.put("data".toByteArray(Charsets.US_ASCII))
        header.putInt(dataSize)
        FileOutputStream(wav).use { out ->
            out.write(header.array())
            pcm.inputStream().use { it.copyTo(out) }
        }
    }

    companion object {
        private const val SAMPLE_RATE = 16000
        private const val CHANNELS = 1
        private const val ENCODING = AudioFormat.ENCODING_PCM_16BIT
        private const val CHANNEL = AudioFormat.CHANNEL_IN_MONO
        private const val MAX_PCM_BYTES = SAMPLE_RATE * 2 * 120 // 120 秒
        private const val MIN_PCM_BYTES = SAMPLE_RATE / 4      // 约 0.25 秒
    }
}
