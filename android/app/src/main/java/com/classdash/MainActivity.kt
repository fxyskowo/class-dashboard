package com.classdash

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.app.Dialog
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.ColorDrawable
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.InputType
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.style.BulletSpan
import android.text.style.LeadingMarginSpan
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.view.inputmethod.InputMethodManager
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Space
import android.widget.Spinner
import android.widget.TextView
import android.widget.Toast
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.time.LocalTime
import java.time.OffsetDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter

/**
 * 班级看板手表端：410×512 单 Activity，原生 View + OkHttp，
 * 所有操作直接读写电脑看板的后端接口。
 */
class MainActivity : Activity() {

    private lateinit var api: Api
    private lateinit var listView: LinearLayout
    private lateinit var statusView: TextView
    private lateinit var scrollView: ScrollView
    private lateinit var clearedBtn: Button

    private val handler = Handler(Looper.getMainLooper())
    private val pollRunnable = object : Runnable {
        override fun run() {
            loadNotices()
            handler.postDelayed(this, POLL_MS)
        }
    }

    private var loading = false
    private var clearedMode = false
    private var lastListBody = ""
    private var currentNotices = JSONArray()
    private var categories = mutableListOf("其他")
    private var subjects = JSONArray()
    private var loginPromptShown = false
    private var loginPromptSuppressed = false
    /** 已下载的附件图片缓存（键=附件 id），避免反复请求。 */
    private val imageCache = HashMap<Int, Bitmap>()
    /** 等待麦克风权限时暂存「开始录音」动作。 */
    private var pendingVoiceStart: (() -> Unit)? = null

    private val timeFmt = DateTimeFormatter.ofPattern("MM-dd HH:mm")

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        api = Api(this)
        listView = findViewById(R.id.list)
        statusView = findViewById(R.id.status)
        scrollView = findViewById(R.id.scroll)
        clearedBtn = findViewById(R.id.btn_cleared)

        setStatus("正在连接…", false)
        findViewById<Button>(R.id.btn_refresh).setOnClickListener {
            loadMeta()
            lastListBody = ""
            loadNotices(force = true)
        }
        findViewById<Button>(R.id.btn_settings).setOnClickListener { openSettings() }
        findViewById<Button>(R.id.btn_add).setOnClickListener { openAdd() }
        findViewById<Button>(R.id.btn_ai).setOnClickListener { openAi() }
        clearedBtn.setOnClickListener { toggleCleared() }

        loadMeta()
        loadNotices(force = true)
    }

    override fun onResume() {
        super.onResume()
        handler.removeCallbacks(pollRunnable)
        handler.post(pollRunnable)
    }

    override fun onPause() {
        super.onPause()
        handler.removeCallbacks(pollRunnable)
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray,
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode != REQ_RECORD_AUDIO) return
        val start = pendingVoiceStart
        pendingVoiceStart = null
        if (grantResults.isNotEmpty() && grantResults[0] == PackageManager.PERMISSION_GRANTED) {
            start?.invoke()
        } else {
            toast("需要麦克风权限")
        }
    }

    private fun hasRecordPermission(): Boolean =
        checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED

    // ---------- 数据加载 ----------

    private fun loadMeta() {
        request("GET", "/api/meta") { r ->
            if (!r.ok) return@request
            val cats = parseObj(r.body)?.optJSONObject("categories") ?: return@request
            val names = cats.keys().asSequence().toList().sorted()
            if (names.isNotEmpty()) categories = names.toMutableList()
        }
        request("GET", "/api/subjects") { r ->
            if (r.ok) parseArr(r.body)?.let { subjects = it }
        }
    }

    private fun loadNotices(force: Boolean = false) {
        if (loading) return
        loading = true
        val path = if (clearedMode) "/api/notices?state=cleared" else "/api/notices"
        request("GET", path) { r ->
            loading = false
            if (!r.ok) {
                setStatus("连接失败：" + errText(r), true)
                return@request
            }
            val body = r.body ?: "[]"
            if (!force && body == lastListBody) {
                updateStatus()
                return@request
            }
            lastListBody = body
            val arr = parseArr(body)
            if (arr == null) {
                setStatus("数据解析失败", true)
                return@request
            }
            val y = scrollView.scrollY
            render(arr)
            scrollView.post { scrollView.scrollTo(0, y) }
            updateStatus()
        }
    }

    private fun updateStatus() {
        val unread = countUnread(currentNotices)
        val base = api.baseUrl.removePrefix("http://").removePrefix("https://")
        val text = if (clearedMode) {
            "$base · 已清除 ${currentNotices.length()} 条 · ${nowTime()}"
        } else {
            "$base · ${currentNotices.length()} 条 · $unread 未确认 · ${nowTime()}"
        }
        setStatus(text, false)
    }

    private fun setStatus(text: String, error: Boolean) {
        statusView.text = text
        statusView.setTextColor(getColor(if (error) R.color.danger else R.color.dim))
    }

    private fun countUnread(arr: JSONArray): Int {
        var n = 0
        for (i in 0 until arr.length()) {
            if (arr.optJSONObject(i)?.text("read_state") == "unread") n++
        }
        return n
    }

    private fun render(arr: JSONArray) {
        currentNotices = arr
        listView.removeAllViews()
        if (arr.length() == 0) {
            val empty = TextView(this).apply {
                text = if (clearedMode) "暂无已清除通知" else "暂无通知"
                textSize = 13f
                setTextColor(getColor(R.color.dim))
                gravity = Gravity.CENTER
                setPadding(0, dp(60), 0, 0)
            }
            listView.addView(empty, LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
            ))
            return
        }

        for (i in 0 until arr.length()) {
            val n = arr.optJSONObject(i) ?: continue
            val card = layoutInflater.inflate(R.layout.item_notice, listView, false)
            val id = n.optInt("id")
            val state = n.text("read_state").ifBlank { "unread" }
            val pinned = n.optBoolean("pinned")
            val unread = state == "unread" && !clearedMode

            card.setBackgroundResource(
                when {
                    unread && pinned -> R.drawable.card_unread_pinned
                    unread -> R.drawable.card_unread
                    pinned -> R.drawable.card_pinned
                    else -> R.drawable.card_bg
                }
            )
            card.findViewById<View>(R.id.dot).visibility = if (unread) View.VISIBLE else View.GONE
            card.findViewById<TextView>(R.id.subject).text =
                n.text("subject_name").ifBlank { n.text("category").ifBlank { "通知" } }
            card.findViewById<TextView>(R.id.time).text =
                timeText(n.text("received_at").ifBlank { n.text("created_at") })
            card.findViewById<TextView>(R.id.summary).text =
                n.text("summary").ifBlank { n.text("original_text") }.ifBlank { "（无内容）" }
            card.findViewById<TextView>(R.id.category).text = n.text("category")

            val badges = mutableListOf<String>()
            if (pinned) badges.add("📌置顶")
            if (n.optBoolean("modified")) badges.add("已修改")
            if (n.optBoolean("merged_group")) badges.add("AI合并")
            val mergeCount = n.optInt("merge_count", 0)
            if (mergeCount > 0) badges.add("含${mergeCount}份")
            val attCount = n.optInt("attachment_count", 0)
            if (attCount > 0) badges.add("📎$attCount")
            val priority = n.text("priority")
            if (priority.isNotEmpty()) badges.add("${priority}优先")
            card.findViewById<TextView>(R.id.badges).text = badges.joinToString(" · ")

            card.setOnClickListener { openDetail(id) }
            val lp = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
            )
            lp.bottomMargin = dp(6)
            listView.addView(card, lp)
        }
    }

    // ---------- 详情 ----------

    private fun openDetail(id: Int) {
        request("GET", "/api/notices/$id") { r ->
            if (!r.ok) {
                toast("加载失败：" + errText(r))
                return@request
            }
            val n = parseObj(r.body) ?: return@request
            showDetail(n)
        }
    }

    private fun showDetail(n: JSONObject) {
        val id = n.optInt("id")
        val state = n.text("read_state").ifBlank { "unread" }
        val pinned = n.optBoolean("pinned")
        val (dialog, content) = makeDialog(R.layout.dialog_detail, 0.97f, 0.94f)

        content.findViewById<TextView>(R.id.d_title).text =
            n.text("subject_name").ifBlank { n.text("category").ifBlank { "通知" } }
        val meta = mutableListOf<String>()
        n.text("category").takeIf { it.isNotEmpty() }?.let { meta.add(it) }
        n.text("source").takeIf { it.isNotEmpty() }?.let { meta.add(sourceLabel(it)) }
        timeText(n.text("received_at").ifBlank { n.text("created_at") })
            .takeIf { it.isNotEmpty() }?.let { meta.add(it) }
        meta.add(stateLabel(state))
        n.text("sender_display_name").takeIf { it.isNotEmpty() }?.let { meta.add(it) }
        content.findViewById<TextView>(R.id.d_meta).text = meta.joinToString(" · ")

        content.findViewById<TextView>(R.id.d_summary).text =
            n.text("summary").ifBlank { "（无摘要，显示原文）" }
        content.findViewById<TextView>(R.id.d_original).text =
            n.text("original_text").ifBlank { "（无原文）" }

        val filesView = content.findViewById<TextView>(R.id.d_files)
        val attachLabel = content.findViewById<TextView>(R.id.d_attach_label)
        val imagesView = content.findViewById<LinearLayout>(R.id.d_images)
        imagesView.removeAllViews()
        val files = n.optJSONArray("attachments")
        // 文件名用 BulletSpan、AI 摘要用悬挂缩进：长文件名换行后仍与项目符号对齐，不再跑到行首。
        val fileLines = SpannableStringBuilder()
        var hasAttachments = false
        var hasFiles = false
        if (files != null) {
            for (i in 0 until files.length()) {
                val f = files.optJSONObject(i) ?: continue
                // 只展示确实挂在这条通知上的附件，防止后端旧数据/缓存把别条通知的文件带进来。
                if (f.optInt("notice_id", id) != id) continue
                hasAttachments = true
                if (isImageAttachment(f)) {
                    addImagePreview(imagesView, f)
                } else {
                    if (fileLines.isNotEmpty()) fileLines.append("\n")
                    val nameStart = fileLines.length
                    fileLines.append(f.text("file_name").ifBlank { "（未命名附件）" })
                    fileLines.setSpan(
                        BulletSpan(dp(6)), nameStart, fileLines.length,
                        Spanned.SPAN_EXCLUSIVE_EXCLUSIVE
                    )
                    val s = f.text("ai_summary")
                    if (s.isNotEmpty()) {
                        fileLines.append("\n")
                        val sumStart = fileLines.length
                        fileLines.append(s)
                        fileLines.setSpan(
                            LeadingMarginSpan.Standard(dp(12)), sumStart, fileLines.length,
                            Spanned.SPAN_EXCLUSIVE_EXCLUSIVE
                        )
                    }
                    hasFiles = true
                }
            }
        }
        filesView.text = fileLines
        filesView.visibility = if (hasFiles) View.VISIBLE else View.GONE
        imagesView.visibility = if (imagesView.childCount > 0) View.VISIBLE else View.GONE
        // 标题固定在图片/文件之前，有任意附件就显示，避免仅有图片时标题消失或串到图片下方。
        attachLabel.visibility = if (hasAttachments) View.VISIBLE else View.GONE

        val actions = mutableListOf<ItemAction>()
        if (state == "cleared") {
            actions += ItemAction("恢复", primary = true) {
                dialog.dismiss()
                patchNotice(id, JSONObject().put("read_state", "unread"), "已恢复到列表")
            }
        } else {
            if (state != "confirmed") {
                actions += ItemAction("收到", primary = true) {
                    dialog.dismiss()
                    patchNotice(id, JSONObject().put("read_state", "confirmed"), "已确认收到")
                }
                if (n.text("source") == "qq") {
                    actions += ItemAction("收到并回复") {
                        dialog.dismiss()
                        patchNotice(
                            id,
                            JSONObject().put("read_state", "confirmed").put("auto_reply", true),
                            "已确认并回复"
                        )
                    }
                }
            } else {
                actions += ItemAction("标为未读") {
                    dialog.dismiss()
                    patchNotice(id, JSONObject().put("read_state", "unread"), "已标为未读")
                }
            }
            actions += ItemAction(if (pinned) "取消置顶" else "置顶") {
                dialog.dismiss()
                patchNotice(id, JSONObject().put("pinned", !pinned), if (pinned) "已取消置顶" else "已置顶")
            }
            actions += ItemAction("编辑") {
                dialog.dismiss()
                openEdit(n)
            }
            actions += ItemAction("主屏原文") {
                dialog.dismiss()
                showOnMainScreen(id)
            }
            actions += ItemAction("单开窗口") {
                dialog.dismiss()
                openPopup(id)
            }
            actions += ItemAction("合并到…") {
                dialog.dismiss()
                openMergePicker(id)
            }
            actions += ItemAction("清除", danger = true) {
                dialog.dismiss()
                patchNotice(id, JSONObject().put("read_state", "cleared"), "已清除")
            }
            if (n.optBoolean("merged_group")) {
                actions += ItemAction("拆分组") {
                    dialog.dismiss()
                    splitGroup(id)
                }
            }
            if (n.optInt("merge_count", 0) > 0) {
                actions += ItemAction("撤销合并") {
                    dialog.dismiss()
                    unmerge(id)
                }
            }
        }

        buildActions(content.findViewById(R.id.d_actions), actions) { dialog.dismiss() }
        content.findViewById<Button>(R.id.d_close).setOnClickListener { dialog.dismiss() }
        dialog.show()
    }

    /** 判断附件是否为图片（优先 mime，其次扩展名），与后端 _is_image_attachment 一致。 */
    private fun isImageAttachment(f: JSONObject): Boolean {
        if (f.text("mime").startsWith("image/")) return true
        return f.text("file_type").lowercase() in IMAGE_EXTS
    }

    /** 在详情里内联一张图片缩略图：命中缓存直接显示，否则下载；点击进入全屏缩放。 */
    private fun addImagePreview(container: LinearLayout, f: JSONObject) {
        val attId = f.optInt("id")
        if (attId <= 0) return
        val iv = ImageView(this).apply {
            layoutParams = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
            ).apply { topMargin = dp(4) }
            adjustViewBounds = true
            scaleType = ImageView.ScaleType.FIT_CENTER
            minimumHeight = dp(60)
            setBackgroundColor(getColor(R.color.line))
            contentDescription = f.text("file_name")
        }
        container.addView(iv)
        val cached = imageCache[attId]
        if (cached != null) {
            iv.setImageBitmap(cached)
            iv.setOnClickListener { openImageZoomer(cached) }
            return
        }
        api.fetchImage("/api/attachments/$attId/file") { bmp ->
            runOnUiThread {
                if (bmp == null) return@runOnUiThread
                imageCache[attId] = bmp
                iv.setImageBitmap(bmp)
                iv.requestLayout()
                iv.setOnClickListener { openImageZoomer(bmp) }
            }
        }
    }

    /** 全屏查看器：黑底 + 可缩放图片，支持捏合缩放、双击、放大后拖动平移。 */
    private fun openImageZoomer(bitmap: Bitmap) {
        val dialog = Dialog(this)
        val root = FrameLayout(this).apply { setBackgroundColor(Color.BLACK) }
        val zoom = ZoomableImageView(this).apply {
            layoutParams = FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT
            )
            setImageBitmap(bitmap)
        }
        root.addView(zoom)
        val close = styledButton("✕")
        val clp = FrameLayout.LayoutParams(dp(34), dp(34), Gravity.TOP or Gravity.END).apply {
            topMargin = dp(10)
            marginEnd = dp(10)
        }
        root.addView(close, clp)
        close.setOnClickListener { dialog.dismiss() }
        dialog.setContentView(root)
        dialog.window?.setBackgroundDrawable(ColorDrawable(Color.BLACK))
        dialog.window?.addFlags(WindowManager.LayoutParams.FLAG_FULLSCREEN)
        dialog.setOnShowListener {
            dialog.window?.setLayout(
                WindowManager.LayoutParams.MATCH_PARENT,
                WindowManager.LayoutParams.MATCH_PARENT
            )
        }
        dialog.show()
    }

    private fun patchNotice(id: Int, body: JSONObject, msg: String) {
        request("PATCH", "/api/notices/$id", body) { r ->
            if (r.ok) {
                toast(msg)
                lastListBody = ""
                loadNotices(force = true)
            } else {
                toast("操作失败：" + errText(r))
            }
        }
    }

    private fun showOnMainScreen(id: Int) {
        request(
            "POST", "/api/ui/show-original",
            JSONObject().put("notice_id", id).put("show", true)
        ) { r ->
            toast(if (r.ok) "已让电脑主屏显示原文" else "操作失败：" + errText(r))
        }
    }

    private fun openPopup(id: Int) {
        request("POST", "/api/notices/$id/popup") { r ->
            if (!r.ok) {
                toast("操作失败：" + errText(r))
                return@request
            }
            val mode = parseObj(r.body)?.text("mode").orEmpty()
            toast(if (mode == "window") "已在电脑上打开独立窗口" else "电脑端不支持独立窗口")
        }
    }

    private fun splitGroup(id: Int) {
        request("POST", "/api/notices/$id/split-group") { r ->
            if (!r.ok) {
                toast("拆分失败：" + errText(r))
                return@request
            }
            val o = parseObj(r.body)
            val note = o?.text("note").orEmpty()
            val count = o?.optInt("count", 0) ?: 0
            toast(
                when {
                    note.isNotEmpty() -> note
                    count <= 1 -> "未拆出多条"
                    else -> "已拆分为 $count 条"
                }
            )
            lastListBody = ""
            loadNotices(force = true)
        }
    }

    private fun unmerge(id: Int) {
        request("POST", "/api/notices/$id/unmerge") { r ->
            toast(if (r.ok) "已撤销最近一次合并" else "撤销失败：" + errText(r))
            if (r.ok) {
                lastListBody = ""
                loadNotices(force = true)
            }
        }
    }

    private fun openMergePicker(sourceId: Int) {
        request("GET", "/api/notices") { r ->
            if (!r.ok) {
                toast("加载失败：" + errText(r))
                return@request
            }
            val all = parseArr(r.body) ?: JSONArray()
            val labels = mutableListOf<String>()
            val ids = mutableListOf<Int>()
            for (i in 0 until all.length()) {
                val o = all.optJSONObject(i) ?: continue
                val oid = o.optInt("id")
                if (oid == sourceId) continue
                ids.add(oid)
                val sub = o.text("subject_name").ifBlank { o.text("category") }
                val text = o.text("summary").ifBlank { o.text("original_text") }
                    .replace('\n', ' ')
                labels.add("[$sub] " + (if (text.length > 16) text.take(16) + "…" else text))
            }
            if (ids.isEmpty()) {
                toast("没有可合并的通知")
                return@request
            }
            android.app.AlertDialog.Builder(this)
                .setTitle("合并到…")
                .setItems(labels.toTypedArray()) { _, which -> merge(sourceId, ids[which]) }
                .setNegativeButton("取消", null)
                .show()
        }
    }

    private fun merge(sourceId: Int, targetId: Int) {
        request("POST", "/api/notices/$sourceId/merge-into/$targetId") { r ->
            if (r.ok) {
                toast("已合并")
                lastListBody = ""
                loadNotices(force = true)
            } else {
                toast("合并失败：" + errText(r))
            }
        }
    }

    // ---------- 编辑 / 添加 ----------

    private fun openEdit(n: JSONObject) {
        val id = n.optInt("id")
        val (dialog, content) = makeDialog(R.layout.dialog_edit, 0.96f, 0.94f)
        val summaryView = content.findViewById<EditText>(R.id.e_summary)
        val originalView = content.findViewById<EditText>(R.id.e_original)
        val catSpinner = content.findViewById<Spinner>(R.id.e_category)
        val subSpinner = content.findViewById<Spinner>(R.id.e_subject)

        summaryView.setText(n.text("summary"))
        originalView.setText(n.text("original_text"))

        val cats = categories.toMutableList()
        val curCat = n.text("category")
        if (curCat.isNotEmpty() && !cats.contains(curCat)) cats.add(curCat)
        catSpinner.adapter = spinnerAdapter(cats)
        catSpinner.setSelection(cats.indexOf(curCat).coerceAtLeast(0))

        val subNames = subjectNames()
        subSpinner.adapter = spinnerAdapter(listOf("（不修改）") + subNames)
        val curSubIndex = indexOfSubjectId(n.optInt("subject_id", -1))
        subSpinner.setSelection(if (curSubIndex >= 0) curSubIndex + 1 else 0)

        content.findViewById<Button>(R.id.e_cancel).setOnClickListener { dialog.dismiss() }
        val ok = content.findViewById<Button>(R.id.e_ok)
        ok.setOnClickListener {
            val original = originalView.text.toString().trim()
            if (original.isEmpty()) {
                toast("原文不能为空")
                return@setOnClickListener
            }
            val body = JSONObject()
                .put("summary", summaryView.text.toString().trim())
                .put("original_text", original)
                .put("category", cats[catSpinner.selectedItemPosition])
            if (subSpinner.selectedItemPosition > 0) {
                body.put("subject_id", subjectIdAt(subSpinner.selectedItemPosition - 1))
            }
            ok.isEnabled = false
            hideKeyboard()
            request("PATCH", "/api/notices/$id", body) { r ->
                if (r.ok) {
                    dialog.dismiss()
                    toast("已保存")
                    lastListBody = ""
                    loadNotices(force = true)
                } else {
                    ok.isEnabled = true
                    toast("保存失败：" + errText(r))
                }
            }
        }
        dialog.show()
    }

    private fun openAdd() {
        val (dialog, content) = makeDialog(R.layout.dialog_add, 0.96f, 0.94f)
        val textView = content.findViewById<EditText>(R.id.a_text)
        val catSpinner = content.findViewById<Spinner>(R.id.a_category)
        val subSpinner = content.findViewById<Spinner>(R.id.a_subject)

        val cats = categories.toMutableList()
        catSpinner.adapter = spinnerAdapter(cats)
        catSpinner.setSelection(cats.indexOf("其他").coerceAtLeast(0))
        subSpinner.adapter = spinnerAdapter(listOf("（无学科）") + subjectNames())

        content.findViewById<Button>(R.id.a_cancel).setOnClickListener { dialog.dismiss() }
        val ok = content.findViewById<Button>(R.id.a_ok)
        ok.setOnClickListener {
            val text = textView.text.toString().trim()
            if (text.isEmpty()) {
                toast("请输入内容")
                return@setOnClickListener
            }
            val body = JSONObject()
                .put("text", text)
                .put("category", cats[catSpinner.selectedItemPosition])
            if (subSpinner.selectedItemPosition > 0) {
                body.put("subject_id", subjectIdAt(subSpinner.selectedItemPosition - 1))
            }
            ok.isEnabled = false
            hideKeyboard()
            request("POST", "/api/notices", body) { r ->
                if (r.ok) {
                    dialog.dismiss()
                    toast("已添加，等待确认收到")
                    lastListBody = ""
                    loadNotices(force = true)
                } else {
                    ok.isEnabled = true
                    toast("添加失败：" + errText(r))
                }
            }
        }
        dialog.show()
    }

    // ---------- AI 指令 ----------

    private fun openAi() {
        val (dialog, content) = makeDialog(R.layout.dialog_ai, 0.98f, 0.95f)
        val input = content.findViewById<EditText>(R.id.ai_input)
        val send = content.findViewById<Button>(R.id.ai_send)
        val voice = content.findViewById<Button>(R.id.ai_voice)
        val out = content.findViewById<TextView>(R.id.ai_out)
        val aiScroll = content.findViewById<ScrollView>(R.id.ai_scroll)
        val recorder = WavRecorder(this)

        out.text = if (api.sessionId.isEmpty()) {
            "新对话：直接说需求，例如「把数学作业置顶」。"
        } else {
            "已接续上一次对话；AI 追问时可直接补充，或点「新对话」重开。"
        }

        content.findViewById<Button>(R.id.ai_close).setOnClickListener { dialog.dismiss() }
        content.findViewById<Button>(R.id.ai_new).setOnClickListener {
            api.sessionId = ""
            out.text = "已开始新对话。"
            toast("AI 对话已重置")
        }

        voice.setOnClickListener {
            if (recorder.isRecording) {
                val wav = recorder.stop()
                if (wav == null) {
                    voice.text = "🎤 语音"
                    toast("录音太短")
                    return@setOnClickListener
                }
                voice.isEnabled = false
                voice.text = "识别中…"
                val before = out.text.toString()
                out.text = "$before\n\n[语音识别中…]"
                val local = api.deepseekKey.isNotBlank()
                val sendAudio: (File, (ApiResult) -> Unit) -> Unit =
                    if (local) { f, cb -> api.transcribeLocally(f, cb) }
                    else { f, cb -> api.uploadAudio(f, cb) }
                sendAudio(wav) { r ->
                    wav.delete()
                    runOnUiThread {
                        voice.isEnabled = true
                        voice.text = "🎤 语音"
                        out.text = before
                        if (!r.ok) {
                            toast("识别失败：" + audioErrText(r, local))
                            if (!local && r.code == 401) onUnauthorized()
                            return@runOnUiThread
                        }
                        val txt = parseObj(r.body)?.text("text").orEmpty().trim()
                        if (txt.isEmpty()) {
                            toast("没听清")
                            return@runOnUiThread
                        }
                        val old = input.text.toString().trim()
                        input.setText(if (old.isEmpty()) txt else "$old\n$txt")
                        input.setSelection(input.text.length)
                        toast("已转文字，可修改后执行")
                    }
                }
            } else {
                val start = {
                    if (recorder.start()) {
                        voice.text = "■ 停止"
                        toast("录音中，再点停止")
                    } else {
                        toast("麦克风不可用")
                    }
                }
                if (hasRecordPermission()) {
                    start()
                } else {
                    pendingVoiceStart = start
                    requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), REQ_RECORD_AUDIO)
                }
            }
        }
        dialog.setOnDismissListener { recorder.cancel() }

        send.setOnClickListener {
            val text = input.text.toString().trim()
            if (text.isEmpty()) {
                toast("请输入指令")
                return@setOnClickListener
            }
            if (!send.isEnabled) return@setOnClickListener
            send.isEnabled = false
            send.text = "执行中…"
            val before = out.text.toString()
            out.text = "$before\n\n> $text\n思考中…"
            hideKeyboard()
            val body = JSONObject().put("text", text)
            if (api.sessionId.isNotEmpty()) body.put("session_id", api.sessionId)
            // 直接调 Api：错误要显示在对话区，401 还要弹登录框
            api.call("POST", "/api/ai/command", body) { r ->
                runOnUiThread {
                    send.isEnabled = true
                    send.text = "执行"
                    if (!r.ok) {
                        out.text = "$before\n\n> $text\n请求失败：" + errText(r)
                        if (r.code == 401) onUnauthorized()
                        return@runOnUiThread
                    }
                    val o = parseObj(r.body)
                    val reply = o?.text("reply").orEmpty().ifBlank { "（无答复）" }
                    val sid = o?.text("session_id").orEmpty()
                    if (sid.isNotEmpty()) api.sessionId = sid
                    val sb = StringBuilder(before)
                        .append("\n\n> ").append(text)
                        .append("\n").append(reply)
                    val acts = o?.optJSONArray("actions")
                    if (acts != null && acts.length() > 0) {
                        sb.append("\n\n已执行：")
                        for (i in 0 until acts.length()) {
                            sb.append("\n• ").append(acts.optString(i))
                        }
                    }
                    out.text = sb.toString()
                    aiScroll.post { aiScroll.fullScroll(View.FOCUS_DOWN) }
                    lastListBody = ""
                    loadNotices(force = true)
                }
            }
        }
        dialog.show()
    }

    // ---------- 设置 / 登录 ----------

    private fun openSettings() {
        val (dialog, content) = makeDialog(R.layout.dialog_settings, 0.96f, 0.94f)
        val urlView = content.findViewById<EditText>(R.id.s_url)
        val userView = content.findViewById<EditText>(R.id.s_user)
        val passView = content.findViewById<EditText>(R.id.s_pass)
        val stateView = content.findViewById<TextView>(R.id.s_state)

        urlView.setText(api.baseUrl)
        userView.setText(api.username)
        stateView.text = "服务器地址用于连接电脑看板；虚拟机默认 10.0.2.2。"

        // 语音识别：本地 Key 优先，未填则上传到电脑端转发
        val dsKeyView = content.findViewById<EditText>(R.id.s_ds_key)
        dsKeyView.setText(api.deepseekKey)
        content.findViewById<Button>(R.id.s_ds_save).setOnClickListener {
            api.deepseekKey = dsKeyView.text.toString().trim()
            stateView.text = if (api.deepseekKey.isEmpty()) {
                "语音识别将走电脑端"
            } else {
                "语音识别将直连 DeepSeek"
            }
            hideKeyboard()
        }

        // 暂时关闭静音：本节课生效，下一时间点自动恢复（调 /api/classisland/focus/override）
        val focusBtn = content.findViewById<Button>(R.id.s_focus_off)
        val focusState = content.findViewById<TextView>(R.id.s_focus_state)
        fun refreshFocus() {
            request("GET", "/api/classisland/status") { r ->
                val cl = parseObj(r.body)
                val active = r.ok && (cl?.optBoolean("mute_active") ?: cl?.optBoolean("focus_active") ?: false)
                val noon = r.ok && (cl?.optBoolean("is_noon_break") ?: false)
                focusBtn.isEnabled = r.ok
                focusBtn.alpha = if (active) 1f else 0.5f
                focusState.text = when {
                    !r.ok -> ""
                    active && noon -> "午休静音中：QQ 已切请勿打扰"
                    active -> "上课静音中：QQ 已切请勿打扰"
                    else -> "当前未静音（QQ 在线）"
                }
            }
        }
        refreshFocus()
        focusBtn.setOnClickListener {
            focusBtn.isEnabled = false
            request("POST", "/api/classisland/focus/override") { r ->
                if (r.ok) {
                    toast("已暂时关闭本节静音（下一时间点恢复）")
                    refreshFocus()
                } else {
                    toast("操作失败：" + errText(r))
                    refreshFocus()
                }
            }
        }

        // 一键切换 QQ 在线状态 / 重启 LLOneBot 框架
        val qqState = content.findViewById<TextView>(R.id.s_qq_state)
        val qqDndBtn = content.findViewById<Button>(R.id.s_qq_dnd)
        val qqOnlineBtn = content.findViewById<Button>(R.id.s_qq_online)
        val qqRestartBtn = content.findViewById<Button>(R.id.s_qq_restart)
        fun qqStatus() {
            request("GET", "/api/status") { r ->
                val o = parseObj(r.body)
                if (r.ok && o != null) {
                    val botUp = o.optBoolean("qq_bot_up")
                    val loggedIn = o.optBoolean("qq_logged_in")
                    val conn = o.optBoolean("qq_connected")
                    qqState.text = when {
                        !botUp -> "QQ 框架未运行（可一键重启）"
                        !loggedIn -> "框架在线，但 QQ 未登录"
                        conn -> "QQ 已连接"
                        else -> "框架在线，WebSocket 未连上"
                    }
                } else {
                    qqState.text = ""
                }
            }
        }
        qqStatus()
        fun setQqStatus(status: String, label: String) {
            qqDndBtn.isEnabled = false
            qqOnlineBtn.isEnabled = false
            request("POST", "/api/qq/set-status", JSONObject().put("status", status)) { r ->
                qqDndBtn.isEnabled = true
                qqOnlineBtn.isEnabled = true
                toast(if (r.ok) "$label 成功" else "操作失败：" + errText(r))
                qqStatus()
            }
        }
        // 远程临时换课：选两节课，下发指令，由 ClassIsland 插件执行
        val swapBtn = content.findViewById<Button>(R.id.s_class_swap)
        val swapState = content.findViewById<TextView>(R.id.s_swap_state)
        fun classLabel(c: JSONObject): String {
            val idx = c.optInt("index", 0) + 1
            val subj = c.text("subject").ifEmpty { "（空）" }
            val teacher = c.text("teacher")
            fun hms(s: Int): String {
                if (s <= 0) return "--:--"
                return try {
                    LocalTime.ofSecondOfDay(s.toLong()).format(DateTimeFormatter.ofPattern("HH:mm"))
                } catch (e: Exception) { "--:--" }
            }
            val span = if (c.isNull("start") || c.isNull("end")) "" else " ${hms(c.optInt("start"))}-${hms(c.optInt("end"))}"
            return "第${idx}节$span  $subj" + if (teacher.isEmpty()) "" else " · $teacher"
        }
        fun pollSwapResult(depth: Int) {
            if (depth <= 0) return
            handler.postDelayed({
                request("GET", "/api/classisland/swap/result") { r ->
                    val o = parseObj(r.body)
                    if (r.ok && o != null && o.optBoolean("done")) {
                        val ok = o.optBoolean("ok")
                        swapState.text = o.text("message")
                        toast(if (ok) "换课成功" else "换课失败：" + o.text("message"))
                    } else {
                        pollSwapResult(depth - 1)
                    }
                }
            }, 2000)
        }
        swapBtn.setOnClickListener {
            swapState.text = "读取课表…"
            request("GET", "/api/classisland/classes") { r ->
                val arr = parseObj(r.body)?.optJSONArray("classes")
                if (!r.ok) {
                    swapState.text = ""
                    toast("读取课表失败：" + errText(r))
                    return@request
                }
                if (arr == null || arr.length() < 2) {
                    swapState.text = "今天没有可互换的课程"
                    return@request
                }
                swapState.text = ""
                val items = ArrayList<JSONObject>()
                for (k in 0 until arr.length()) arr.optJSONObject(k)?.let { items.add(it) }
                val labels = items.map { classLabel(it) }.toTypedArray()
                AlertDialog.Builder(this)
                    .setTitle("换课：选择第一节")
                    .setItems(labels) { _, pos ->
                        val first = items[pos]
                        val rest = items.filter { it.optInt("index") != first.optInt("index") }
                        if (rest.isEmpty()) return@setItems
                        val restLabels = rest.map { classLabel(it) }.toTypedArray()
                        AlertDialog.Builder(this)
                            .setTitle("与哪一节互换？")
                            .setItems(restLabels) { _, pos2 ->
                                val second = rest[pos2]
                                swapState.text = "已发送，等待 ClassIsland 执行…"
                                request(
                                    "POST", "/api/classisland/swap",
                                    JSONObject()
                                        .put("i", first.optInt("index"))
                                        .put("j", second.optInt("index"))
                                ) { rr ->
                                    val o = parseObj(rr.body)
                                    if (rr.ok && (o?.optBoolean("ok") ?: false)) {
                                        toast("换课指令已下发")
                                        pollSwapResult(5)
                                    } else {
                                        swapState.text = ""
                                        toast("下发失败：" + (o?.text("error")?.ifEmpty { null } ?: errText(rr)))
                                    }
                                }
                            }
                            .setNegativeButton("取消", null)
                            .show()
                    }
                    .setNegativeButton("取消", null)
                    .show()
            }
        }

        // 远程临时调课：选一节课改成指定学科，由 ClassIsland 插件执行
        val setSubjectBtn = content.findViewById<Button>(R.id.s_class_set_subject)
        setSubjectBtn.setOnClickListener {
            swapState.text = "读取课表…"
            request("GET", "/api/classisland/classes") { r ->
                val arr = parseObj(r.body)?.optJSONArray("classes")
                if (!r.ok) {
                    swapState.text = ""
                    toast("读取课表失败：" + errText(r))
                    return@request
                }
                if (arr == null || arr.length() == 0) {
                    swapState.text = "今天没有可修改的课程"
                    return@request
                }
                swapState.text = ""
                val items = ArrayList<JSONObject>()
                for (k in 0 until arr.length()) arr.optJSONObject(k)?.let { items.add(it) }
                val labels = items.map { classLabel(it) }.toTypedArray()
                AlertDialog.Builder(this)
                    .setTitle("临时改学科：选择课节")
                    .setItems(labels) { _, pos ->
                        val target = items[pos]
                        // 学科选项来自 ClassIsland 档案（与插件执行时匹配的同一份名单）
                        request("GET", "/api/classisland/subjects") { sr ->
                            val subArr = parseObj(sr.body)?.optJSONArray("subjects")
                            if (!sr.ok) {
                                toast("读取学科失败：" + errText(sr))
                                return@request
                            }
                            val subNames = ArrayList<String>()
                            if (subArr != null) {
                                for (k in 0 until subArr.length()) {
                                    val nm = subArr.optString(k, "").trim()
                                    if (nm.isNotEmpty()) subNames.add(nm)
                                }
                            }
                            if (subNames.isEmpty()) {
                                toast("没有可选的学科")
                                return@request
                            }
                            AlertDialog.Builder(this)
                                .setTitle("改成哪个学科？")
                                .setItems(subNames.toTypedArray()) { _, pos2 ->
                                    val subj = subNames[pos2]
                                    swapState.text = "已发送，等待 ClassIsland 执行…"
                                    request(
                                        "POST", "/api/classisland/set-subject",
                                        JSONObject()
                                            .put("i", target.optInt("index"))
                                            .put("subject", subj)
                                    ) { rr ->
                                        val o = parseObj(rr.body)
                                        if (rr.ok && (o?.optBoolean("ok") ?: false)) {
                                            toast("调课指令已下发")
                                            pollSwapResult(5)
                                        } else {
                                            swapState.text = ""
                                            toast("下发失败：" + (o?.text("error")?.ifEmpty { null } ?: errText(rr)))
                                        }
                                    }
                                }
                                .setNegativeButton("取消", null)
                                .show()
                        }
                    }
                    .setNegativeButton("取消", null)
                    .show()
            }
        }

        qqDndBtn.setOnClickListener { setQqStatus("dnd", "切换请勿打扰") }
        qqOnlineBtn.setOnClickListener { setQqStatus("online", "恢复在线") }
        qqRestartBtn.setOnClickListener {
            qqRestartBtn.isEnabled = false
            qqState.text = "正在重启 QQ 框架…"
            request("POST", "/api/qq/restart") { r ->
                qqRestartBtn.isEnabled = true
                val o = parseObj(r.body)
                val detail = o?.text("detail").orEmpty()
                toast(if (r.ok) "重启指令已发出" else "重启失败：" + errText(r))
                if (detail.isNotEmpty()) qqState.text = detail
                android.os.Handler(mainLooper).postDelayed({ qqStatus() }, 5000)
            }
        }

        content.findViewById<Button>(R.id.s_close).setOnClickListener { dialog.dismiss() }

        content.findViewById<Button>(R.id.s_test).setOnClickListener {
            val url = normalizeUrl(urlView.text.toString())
            api.baseUrl = url
            urlView.setText(url)
            stateView.text = "正在连接…"
            api.call("GET", "/api/auth/status", null) { r ->
                runOnUiThread {
                    if (!r.ok) {
                        stateView.text = "连接失败：" + errText(r)
                        return@runOnUiThread
                    }
                    val o = parseObj(r.body)
                    val enabled = o?.optBoolean("enabled") ?: false
                    val authed = o?.optBoolean("authenticated") ?: true
                    stateView.text = "连接成功：$url" + when {
                        !enabled -> " · 未启用验证"
                        authed -> " · 已验证"
                        else -> " · 需要登录"
                    }
                    lastListBody = ""
                    loadNotices(force = true)
                    loadMeta()
                }
            }
        }

        content.findViewById<Button>(R.id.s_login).setOnClickListener {
            api.baseUrl = normalizeUrl(urlView.text.toString())
            urlView.setText(api.baseUrl)
            val u = userView.text.toString().trim()
            val p = passView.text.toString()
            stateView.text = "登录中…"
            api.call(
                "POST", "/api/auth/login",
                JSONObject().put("username", u).put("password", p)
            ) { r ->
                runOnUiThread {
                    if (!r.ok) {
                        stateView.text = "登录失败：" + errText(r)
                        return@runOnUiThread
                    }
                    val token = parseObj(r.body)?.text("token").orEmpty()
                    api.token = token
                    api.username = u
                    loginPromptSuppressed = false
                    stateView.text = if (token.isEmpty()) "服务未启用验证，无需登录" else "登录成功"
                    lastListBody = ""
                    loadNotices(force = true)
                }
            }
        }

        content.findViewById<Button>(R.id.s_logout).setOnClickListener {
            api.call("POST", "/api/auth/logout") { r ->
                runOnUiThread {
                    api.token = ""
                    stateView.text = if (r.ok) "已退出登录" else "已清除本机登录状态"
                }
            }
        }

        content.findViewById<Button>(R.id.s_ai_new).setOnClickListener {
            api.sessionId = ""
            toast("AI 对话已清空")
            stateView.text = "AI 对话已清空"
        }
        dialog.show()
    }

    private fun onUnauthorized() {
        if (loginPromptShown || loginPromptSuppressed || isFinishing) return
        loginPromptShown = true
        var succeeded = false
        val dialog = Dialog(this)
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(14), dp(12), dp(14), dp(12))
            background = getDrawable(R.drawable.panel_bg)
        }
        box.addView(TextView(this).apply {
            text = "需要登录"
            textSize = 14f
            setTextColor(getColor(R.color.text))
            setTypeface(Typeface.DEFAULT_BOLD)
        })
        box.addView(TextView(this).apply {
            text = "看板已开启远程访问验证"
            textSize = 10f
            setTextColor(getColor(R.color.dim))
            setPadding(0, dp(2), 0, dp(4))
        })
        val user = EditText(this).apply {
            hint = "用户名"
            textSize = 12f
            setTextColor(getColor(R.color.text))
            inputType = InputType.TYPE_CLASS_TEXT
            setText(api.username)
        }
        val pass = EditText(this).apply {
            hint = "密码"
            textSize = 12f
            setTextColor(getColor(R.color.text))
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
        }
        box.addView(user, LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        ))
        box.addView(pass, LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
        ))
        val loginBtn = styledButton("登录", primary = true)
        val lp = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(40))
        lp.topMargin = dp(8)
        box.addView(loginBtn, lp)

        dialog.setContentView(box)
        dialog.window?.setBackgroundDrawable(ColorDrawable(Color.TRANSPARENT))
        dialog.window?.addFlags(WindowManager.LayoutParams.FLAG_DIM_BEHIND)
        dialog.window?.setDimAmount(0.6f)
        dialog.setOnShowListener {
            dialog.window?.setLayout(
                (resources.displayMetrics.widthPixels * 0.92f).toInt(),
                WindowManager.LayoutParams.WRAP_CONTENT
            )
            dialog.window?.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE)
        }
        dialog.setOnDismissListener {
            loginPromptShown = false
            // 用户取消后不再每 5 秒弹一次；可在设置里手动登录
            if (!succeeded) loginPromptSuppressed = true
        }

        loginBtn.setOnClickListener {
            val u = user.text.toString().trim()
            val p = pass.text.toString()
            loginBtn.isEnabled = false
            api.call(
                "POST", "/api/auth/login",
                JSONObject().put("username", u).put("password", p)
            ) { r ->
                runOnUiThread {
                    loginBtn.isEnabled = true
                    if (!r.ok) {
                        toast("登录失败：" + errText(r))
                        return@runOnUiThread
                    }
                    api.token = parseObj(r.body)?.text("token").orEmpty()
                    api.username = u
                    succeeded = true
                    loginPromptSuppressed = false
                    dialog.dismiss()
                    toast("登录成功")
                    lastListBody = ""
                    loadNotices(force = true)
                }
            }
        }
        dialog.show()
    }

    // ---------- UI 工具 ----------

    private inner class ItemAction(
        val label: String,
        val primary: Boolean = false,
        val danger: Boolean = false,
        val onClick: () -> Unit
    )

    private fun buildActions(container: LinearLayout, actions: List<ItemAction>, onClose: () -> Unit) {
        container.removeAllViews()
        var i = 0
        while (i < actions.size) {
            val row = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
            for (j in 0 until 2) {
                val idx = i + j
                if (idx >= actions.size) {
                    row.addView(Space(this), LinearLayout.LayoutParams(0, 1, 1f))
                    continue
                }
                val a = actions[idx]
                val b = styledButton(a.label, a.primary, a.danger)
                b.setOnClickListener { a.onClick() }
                val lp = LinearLayout.LayoutParams(0, dp(38), 1f)
                if (j == 1) lp.marginStart = dp(5)
                row.addView(b, lp)
            }
            val rlp = LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT
            )
            rlp.topMargin = dp(5)
            container.addView(row, rlp)
            i += 2
        }
        val close = styledButton("关闭")
        close.setTextColor(getColor(R.color.dim))
        close.setOnClickListener { onClose() }
        val clp = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(38))
        clp.topMargin = dp(5)
        container.addView(close, clp)
    }

    private fun styledButton(label: String, primary: Boolean = false, danger: Boolean = false): Button {
        return Button(this).apply {
            text = label
            textSize = 11f
            isAllCaps = false
            setTextColor(getColor(if (primary) R.color.bg else if (danger) R.color.danger else R.color.text))
            background = getDrawable(if (primary) R.drawable.btn_primary else R.drawable.btn_bg)
            minWidth = 0
            minimumWidth = 0
            minHeight = 0
            minimumHeight = 0
            setPadding(0, 0, 0, 0)
        }
    }

    private fun makeDialog(layoutRes: Int, widthRatio: Float, heightRatio: Float?): Pair<Dialog, View> {
        val dialog = Dialog(this)
        val content = layoutInflater.inflate(layoutRes, null)
        dialog.setContentView(content)
        val window = dialog.window
        if (window != null) {
            window.setBackgroundDrawable(ColorDrawable(Color.TRANSPARENT))
            window.addFlags(WindowManager.LayoutParams.FLAG_DIM_BEHIND)
            window.setDimAmount(0.55f)
            window.setSoftInputMode(WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE)
            val dm = resources.displayMetrics
            val w = (dm.widthPixels * widthRatio).toInt()
            val h = if (heightRatio == null) WindowManager.LayoutParams.WRAP_CONTENT
            else (dm.heightPixels * heightRatio).toInt()
            dialog.setOnShowListener { window.setLayout(w, h) }
        }
        return dialog to content
    }

    private fun spinnerAdapter(items: List<String>): ArrayAdapter<String> {
        val adapter = ArrayAdapter(this, R.layout.spinner_item, items)
        adapter.setDropDownViewResource(R.layout.spinner_dropdown)
        return adapter
    }

    private fun subjectNames(): List<String> {
        val names = mutableListOf<String>()
        for (i in 0 until subjects.length()) {
            val name = subjects.optJSONObject(i)?.text("name").orEmpty()
            if (name.isNotEmpty()) names.add(name)
        }
        return names
    }

    private fun subjectIdAt(index: Int): Int {
        return subjects.optJSONObject(index)?.optInt("id", 0) ?: 0
    }

    private fun indexOfSubjectId(id: Int): Int {
        if (id <= 0) return -1
        for (i in 0 until subjects.length()) {
            if (subjects.optJSONObject(i)?.optInt("id", -1) == id) return i
        }
        return -1
    }

    private fun toggleCleared() {
        clearedMode = !clearedMode
        clearedBtn.text = if (clearedMode) "返回" else "已清除"
        lastListBody = ""
        scrollView.scrollTo(0, 0)
        loadNotices(force = true)
    }

    private fun request(method: String, path: String, body: JSONObject? = null, cb: (ApiResult) -> Unit) {
        api.call(method, path, body) { r ->
            runOnUiThread {
                if (r.code == 401) {
                    setStatus("需要登录：请在设置中填写账号", true)
                    onUnauthorized()
                }
                // 401 也要回调：调用方靠它复位 loading / 按钮状态
                cb(r)
            }
        }
    }

    private fun parseObj(raw: String?): JSONObject? = try {
        JSONObject(raw ?: "")
    } catch (e: Exception) {
        null
    }

    /** Android 的 optString 遇到 JSON null 会返回 "null"，统一当空串处理。 */
    private fun JSONObject.text(key: String): String {
        val value = opt(key)
        if (value == null || value == JSONObject.NULL) return ""
        val s = value.toString()
        return if (s == "null") "" else s
    }

    private fun parseArr(raw: String?): JSONArray? = try {
        JSONArray(raw ?: "")
    } catch (e: Exception) {
        null
    }

    private fun errText(r: ApiResult): String {
        r.error?.let { return it }
        if (r.code == 401) return "需要登录，请在设置中填写账号"
        val detail = parseObj(r.body)?.text("detail").orEmpty()
        return detail.ifEmpty { "HTTP ${r.code}" }
    }

    /** 语音识别错误：本地直连 DeepSeek 时错误体是 {"error":{"message":...}}。 */
    private fun audioErrText(r: ApiResult, local: Boolean): String {
        r.error?.let { return it }
        val body = parseObj(r.body)
        val detail = body?.text("detail").orEmpty()
        if (detail.isNotEmpty()) return detail
        val msg = body?.optJSONObject("error")?.text("message").orEmpty()
        if (msg.isNotEmpty()) return msg
        if (r.code == 401) {
            return if (local) "DeepSeek Key 无效或已过期" else "需要登录，请在设置中填写账号"
        }
        return "HTTP ${r.code}"
    }

    private fun normalizeUrl(raw: String): String {
        var url = raw.trim().ifEmpty { Api.DEFAULT_URL }
        if (!url.startsWith("http://") && !url.startsWith("https://")) url = "http://$url"
        return url.trimEnd('/')
    }

    private fun timeText(iso: String): String {
        if (iso.isBlank()) return ""
        return try {
            OffsetDateTime.parse(iso)
                .atZoneSameInstant(ZoneId.systemDefault())
                .format(timeFmt)
        } catch (e: Exception) {
            iso.replace('T', ' ').take(16)
        }
    }

    private fun stateLabel(state: String): String = when (state) {
        "unread" -> "未确认"
        "confirmed" -> "已确认"
        "cleared" -> "已清除"
        else -> state
    }

    private fun sourceLabel(source: String): String = when (source) {
        "qq" -> "QQ"
        "zhxy" -> "智慧校园"
        "manual" -> "手动"
        "folder" -> "文件"
        else -> source
    }

    private fun nowTime(): String = LocalTime.now().format(DateTimeFormatter.ofPattern("HH:mm"))

    private fun toast(msg: String) {
        Toast.makeText(this, msg, Toast.LENGTH_SHORT).show()
    }

    private fun dp(value: Int): Int = (value * resources.displayMetrics.density).toInt()

    private fun hideKeyboard() {
        val imm = getSystemService(INPUT_METHOD_SERVICE) as InputMethodManager
        currentFocus?.let { imm.hideSoftInputFromWindow(it.windowToken, 0) }
    }

    companion object {
        private const val POLL_MS = 5000L
        private const val REQ_RECORD_AUDIO = 9001
        private val IMAGE_EXTS = setOf("png", "jpg", "jpeg", "gif", "bmp", "webp", "heic")
    }
}
