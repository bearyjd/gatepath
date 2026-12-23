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
    fun `a redirect hop nobody reported counts as the page while nothing is showing`() {
        tracker.requested("http://portal.example/")
        assertTrue(tracker.isMainFrame("https://unreported.example/"))
        tracker.started("http://portal.example/done")
        assertFalse(tracker.isMainFrame("https://unreported.example/"))
        tracker.started("about:blank#gatepath-1")
        assertTrue("nothing is showing again", tracker.isMainFrame("https://unreported.example/"))
    }

    @Test
    fun `a page still showing during a navigation, or after one that opened nothing, keeps its embeds its own`() {
        tracker.started("http://portal.example/login")
        tracker.requested("http://files.example/terms.pdf")
        assertFalse(tracker.isMainFrame("https://www.google-analytics.com/collect"))
        assertTrue("the navigation itself still counts", tracker.isMainFrame("http://files.example/terms.pdf"))
    }

    @Test
    fun `origins compare without case, default port, path or odd query characters`() {
        tracker.started("https://Login.Example/a?x={y}|z")
        assertTrue(tracker.isMainFrame("https://login.example:443/b#c d"))
        assertFalse(tracker.isMainFrame("https://login.example:8443/b"))
        assertFalse(tracker.isMainFrame("http://login.example/b"))
    }

    @Test
    fun `an unreadable or missing url matches nothing once a page is showing`() {
        tracker.started("http://portal.example/")
        assertFalse(tracker.isMainFrame(null))
        assertFalse(tracker.isMainFrame("not a url"))
    }
}
