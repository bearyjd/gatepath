package com.ventouxlabs.gatepath

import java.io.File
import javax.xml.parsers.DocumentBuilderFactory
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.w3c.dom.Element

class GatepathThemeTest {
    @Test
    fun `Compose theme defaults to the system setting`() {
        val source = mainRoot.resolve("java/com/ventouxlabs/gatepath/ui/theme/Theme.kt").readText()
        assertTrue(
            "Callers that omit darkTheme must follow Android's setting",
            Regex("fun\\s+GatepathTheme\\s*\\(\\s*darkTheme\\s*:\\s*Boolean\\s*=\\s*isSystemInDarkTheme\\(\\s*\\)")
                .containsMatchIn(source),
        )
    }

    @Test
    fun `night window uses a dark platform theme and keeps the portal color preference`() {
        val nightTheme = mainRoot.resolve("res/values-night/themes.xml")
        assertTrue("The night configuration needs its own window theme", nightTheme.isFile)
        val styles = DocumentBuilderFactory.newInstance().newDocumentBuilder()
            .parse(nightTheme).getElementsByTagName("style")
        val theme = (0 until styles.length).map { styles.item(it) as Element }
            .single { it.getAttribute("name") == "Theme.Gatepath" }
        assertEquals("android:Theme.Material.NoActionBar", theme.getAttribute("parent"))
        val items = theme.getElementsByTagName("item")
        val attributes = (0 until items.length).map { items.item(it) as Element }
            .associate { it.getAttribute("name") to it.textContent.trim() }
        assertEquals("true", attributes["android:isLightTheme"])
        assertEquals("false", attributes["android:forceDarkAllowed"])
    }

    private val mainRoot: File
        get() {
            val root = File(System.getProperty("gatepath.repo.root") ?: System.getProperty("user.dir"))
            return generateSequence(root.absoluteFile) { it.parentFile }
                .map { it.resolve("android/app/src/main") }
                .first { it.isDirectory }
        }
}
