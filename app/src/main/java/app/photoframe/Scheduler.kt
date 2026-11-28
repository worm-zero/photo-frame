package app.photoframe

import android.annotation.SuppressLint
import android.app.AlarmManager
import android.app.PendingIntent
import android.app.admin.DeviceAdminReceiver
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.PowerManager
import android.util.Log
import java.util.Calendar

/**
 * The on/off schedule. During the day the slideshow keeps the screen on. At bedtime it
 * lets the screen go off (instantly, if "instant screen-off" is allowed). Each morning an
 * alarm wakes the tablet and brings the slideshow back.
 */
object Scheduler {

    fun isDaytime(p: Prefs, cal: Calendar = Calendar.getInstance()): Boolean {
        if (!p.scheduleEnabled) return true
        val now = cal.get(Calendar.HOUR_OF_DAY) * 60 + cal.get(Calendar.MINUTE)
        val on = p.onMinutes
        val off = p.offMinutes
        return when {
            on == off -> true
            on < off -> now in on until off
            else -> now >= on || now < off // e.g. on 22:00, off 06:00
        }
    }

    @SuppressLint("ScheduleExactAlarm", "MissingPermission")
    fun scheduleNextWake(ctx: Context) {
        val prefs = (ctx.applicationContext as FrameApp).prefs
        val am = ctx.getSystemService(AlarmManager::class.java) ?: return
        val pi = PendingIntent.getBroadcast(
            ctx, 1, Intent(ctx, WakeReceiver::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        am.cancel(pi)
        if (!prefs.scheduleEnabled) return

        val cal = Calendar.getInstance().apply {
            set(Calendar.HOUR_OF_DAY, prefs.onMinutes / 60)
            set(Calendar.MINUTE, prefs.onMinutes % 60)
            set(Calendar.SECOND, 0)
            set(Calendar.MILLISECOND, 0)
            if (timeInMillis <= System.currentTimeMillis() + 1000) add(Calendar.DAY_OF_MONTH, 1)
        }
        val exactAllowed = Build.VERSION.SDK_INT < 31 || am.canScheduleExactAlarms()
        if (exactAllowed) {
            am.setExactAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, cal.timeInMillis, pi)
        } else {
            am.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, cal.timeInMillis, pi)
        }
    }

    fun openFrame(ctx: Context) {
        try {
            ctx.startActivity(
                Intent(ctx, FrameActivity::class.java)
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP),
            )
        } catch (e: Exception) {
            Log.w("PhotoFrame", "Couldn't bring the slideshow to the front", e)
        }
    }
}

/** Morning alarm: light the screen and show the slideshow. */
class WakeReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val pm = context.getSystemService(PowerManager::class.java)
        @Suppress("DEPRECATION")
        val lock = pm?.newWakeLock(
            PowerManager.SCREEN_BRIGHT_WAKE_LOCK or
                PowerManager.ACQUIRE_CAUSES_WAKEUP or
                PowerManager.ON_AFTER_RELEASE,
            "photoframe:morning",
        )
        lock?.acquire(10_000L)
        Scheduler.openFrame(context)
        Scheduler.scheduleNextWake(context)
    }
}

/** After a restart or an update: re-arm the alarm and, in the daytime, start the slideshow. */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        Scheduler.scheduleNextWake(context)
        val prefs = (context.applicationContext as FrameApp).prefs
        if (Scheduler.isDaytime(prefs)) Scheduler.openFrame(context)
    }
}

/** Only used for "lock the screen now" at bedtime. */
class AdminReceiver : DeviceAdminReceiver()
