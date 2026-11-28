package app.photoframe

import android.app.Application

/** Holds the single shared copy of settings, sign-in, photo list and download queue. */
class FrameApp : Application() {
    lateinit var prefs: Prefs
    lateinit var auth: Auth
    lateinit var graph: Graph
    lateinit var library: Library
    lateinit var queue: PhotoQueue

    override fun onCreate() {
        super.onCreate()
        prefs = Prefs(this)
        auth = Auth(prefs)
        graph = Graph(auth)
        library = Library(this, prefs, graph).also { it.load() }
        queue = PhotoQueue(this, prefs, library, graph)
        Scheduler.scheduleNextWake(this)
    }
}
