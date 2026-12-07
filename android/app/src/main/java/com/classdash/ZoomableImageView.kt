package com.classdash

import android.content.Context
import android.graphics.Bitmap
import android.graphics.Matrix
import android.graphics.RectF
import android.util.AttributeSet
import android.view.GestureDetector
import android.view.MotionEvent
import android.view.ScaleGestureDetector
import android.widget.ImageView

/**
 * 可缩放图片控件：双指捏合缩放、放大后拖动平移、双击在 1× 与 3× 间切换。
 * 零第三方依赖，基于 Matrix + ScaleGestureDetector。
 *
 * 初始按 fitCenter 铺满控件；[scale] 为用户相对初始的放大倍数（1×~4×）。
 */
class ZoomableImageView @JvmOverloads constructor(
    context: Context,
    attrs: AttributeSet? = null
) : ImageView(context, attrs) {

    private val matrix = Matrix()
    private var scale = MIN_SCALE

    private val scaleDetector = ScaleGestureDetector(
        context,
        object : ScaleGestureDetector.SimpleOnScaleGestureListener() {
            override fun onScale(detector: ScaleGestureDetector): Boolean {
                val factor = detector.scaleFactor
                if (factor <= 0f) return true
                val bounded = (scale * factor).coerceIn(MIN_SCALE, MAX_SCALE)
                val f = bounded / scale
                if (f == 1f) return true
                scale = bounded
                matrix.postScale(f, f, detector.focusX, detector.focusY)
                clamp()
                imageMatrix = matrix
                return true
            }
        }
    )

    private val gestureDetector = GestureDetector(
        context,
        object : GestureDetector.SimpleOnGestureListener() {
            override fun onDown(e: MotionEvent): Boolean = true

            override fun onScroll(
                e1: MotionEvent?,
                e2: MotionEvent,
                distanceX: Float,
                distanceY: Float
            ): Boolean {
                if (scale <= MIN_SCALE + 0.01f) return false
                matrix.postTranslate(-distanceX, -distanceY)
                clamp()
                imageMatrix = matrix
                return true
            }

            override fun onDoubleTap(e: MotionEvent): Boolean {
                val target = if (scale > MIN_SCALE + 0.01f) MIN_SCALE else DOUBLE_TAP_SCALE
                zoomTo(target, e.x, e.y)
                return true
            }
        }
    )

    init {
        scaleType = ScaleType.MATRIX
    }

    override fun setImageBitmap(bm: Bitmap?) {
        super.setImageBitmap(bm)
        resetToFit()
    }

    override fun onSizeChanged(w: Int, h: Int, oldw: Int, oldh: Int) {
        super.onSizeChanged(w, h, oldw, oldh)
        resetToFit()
    }

    override fun onTouchEvent(event: MotionEvent): Boolean {
        scaleDetector.onTouchEvent(event)
        gestureDetector.onTouchEvent(event)
        return true
    }

    /** 按 fitCenter 重新计算初始矩阵，并重置缩放。 */
    fun resetToFit() {
        val d = drawable ?: return
        val vw = width.toFloat()
        val vh = height.toFloat()
        val iw = d.intrinsicWidth.toFloat()
        val ih = d.intrinsicHeight.toFloat()
        if (vw <= 0f || vh <= 0f || iw <= 0f || ih <= 0f) return
        val s = minOf(vw / iw, vh / ih)
        matrix.setScale(s, s)
        matrix.postTranslate((vw - iw * s) / 2f, (vh - ih * s) / 2f)
        scale = MIN_SCALE
        imageMatrix = matrix
    }

    private fun zoomTo(target: Float, focusX: Float, focusY: Float) {
        val bounded = target.coerceIn(MIN_SCALE, MAX_SCALE)
        val f = bounded / scale
        scale = bounded
        matrix.postScale(f, f, focusX, focusY)
        clamp()
        imageMatrix = matrix
    }

    /** 平移钳制：图片小于控件时居中；大于控件时边缘不留白。 */
    private fun clamp() {
        val d = drawable ?: return
        val vw = width.toFloat()
        val vh = height.toFloat()
        if (vw <= 0f || vh <= 0f) return
        val rect = RectF(0f, 0f, d.intrinsicWidth.toFloat(), d.intrinsicHeight.toFloat())
        matrix.mapRect(rect)
        var dx = 0f
        var dy = 0f
        if (rect.width() <= vw) {
            dx = (vw - rect.width()) / 2f - rect.left
        } else if (rect.left > 0f) {
            dx = -rect.left
        } else if (rect.right < vw) {
            dx = vw - rect.right
        }
        if (rect.height() <= vh) {
            dy = (vh - rect.height()) / 2f - rect.top
        } else if (rect.top > 0f) {
            dy = -rect.top
        } else if (rect.bottom < vh) {
            dy = vh - rect.bottom
        }
        if (dx != 0f || dy != 0f) matrix.postTranslate(dx, dy)
    }

    private companion object {
        const val MIN_SCALE = 1f
        const val MAX_SCALE = 4f
        const val DOUBLE_TAP_SCALE = 3f
    }
}
