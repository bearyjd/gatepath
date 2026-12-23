package com.ventouxlabs.gatepath

import com.ventouxlabs.gatepath.ui.MainFrameTracker
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class MainFrameTrackerTest {
    private val tracker = MainFrameTracker()

    @Test
    fun `a bad certificate on an embedded resource is not the page's`() {
        tracker.requested("http://portal.example/login")
        tracker.started("http://portal.example/login")
        assertFalse(tracker.isMainFrame("https://www.google-analytics.com/ga.js"))
        assertFalse(tracker.isMainFrame("https://portal.example.evil.example/x.js"))
    }

    @Test
    fun `the page's own certificate is`() {
        tracker.started("http://portal.example/")
        tracker.requested("https://login.example/start?sid=1")
        assertTrue(tracker.isMainFrame("https://login.example/start?sid=1"))
    }

    @Test
    fun `a redirect hop nobody reported still counts as the page`() {
        tracker.started("http://portal.example/")
        tracker.requested("http://portal.example/continue")
        assertTrue(tracker.isMainFrame("https://unreported.example/"))
        tracker.started("http://portal.example/done")
        assertFalse(tracker.isMainFrame("https://unreported.example/"))
    }

    @Test
    fun `origins compare without case, default port, path or odd query characters`() {
        tracker.started("https://Login.Example/a?x={y}|z")
        assertTrue(tracker.isMainFrame("https://login.example:443/b#c d"))
        assertFalse(tracker.isMainFrame("https://login.example:8443/b"))
        assertFalse(tracker.isMainFrame("http://login.example/b"))
    }

    @Test
    fun `an unreadable or missing url matches nothing once a page has started`() {
        tracker.started(null)
        assertFalse(tracker.isMainFrame(null))
        assertFalse(tracker.isMainFrame("not a url"))
    }
}
