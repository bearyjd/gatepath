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
        assertTrue(
            "The system setting must select the matching palette",
            Regex("val\\s+colorScheme\\s*=\\s*if\\s*\\(darkTheme\\)\\s*DarkColors\\s+else\\s+LightColors")
                .containsMatchIn(source),
        )
        assertTrue(
            "MaterialTheme must receive the selected palette",
            Regex("""MaterialTheme\s*\(\s*colorScheme\s*=\s*colorScheme\s*,""")
                .containsMatchIn(source),
        )
    }

    @Test
    fun `night window identifies itself as dark to Android`() {
        val theme = nightThemeStyle()
        assertEquals("android:Theme.Material.NoActionBar", theme.getAttribute("parent"))
        val attributes = themeAttributes(theme)
        assertEquals("false", attributes["android:isLightTheme"])
        assertEquals("false", attributes["android:forceDarkAllowed"])
    }

    @Test
    fun `night window background resolves to a named color for the splash screen`() {
        val theme = nightThemeStyle()
        val colorName = "gatepath_night_window_background"
        assertEquals("@color/$colorName", themeAttributes(theme)["android:windowBackground"])
        val colors = DocumentBuilderFactory.newInstance().newDocumentBuilder()
            .parse(mainRoot.resolve("res/values/colors.xml")).getElementsByTagName("color")
        val background = (0 until colors.length).map { colors.item(it) as Element }
            .single { it.getAttribute("name") == colorName }
        assertEquals("#111316", background.textContent.trim())
    }

    @Test
    fun `portal WebView receives a light theme that preserves its page color preference`() {
        val source = mainRoot.resolve("java/com/ventouxlabs/gatepath/ui/GatepathWebView.kt").readText()
        assertTrue(
            "The WebView must use the platform theme wrapper",
            source.lineSequence().any { it == "import android.view.ContextThemeWrapper" },
        )
        assertTrue(
            "The WebView constructor must receive the original context wrapped in a light theme",
            Regex(
                """WebView\(\s*ContextThemeWrapper\(\s*context\s*,\s*android\.R\.style\.Theme_Material_Light_NoActionBar\s*,?\s*\)\s*,?\s*\)""",
            ).containsMatchIn(source),
        )
    }

    private fun nightThemeStyle(): Element {
        val nightTheme = mainRoot.resolve("res/values-night/themes.xml")
        assertTrue("The night configuration needs its own window theme", nightTheme.isFile)
        val styles = DocumentBuilderFactory.newInstance().newDocumentBuilder()
            .parse(nightTheme).getElementsByTagName("style")
        return (0 until styles.length).map { styles.item(it) as Element }
            .single { it.getAttribute("name") == "Theme.Gatepath" }
    }

    private fun themeAttributes(theme: Element): Map<String, String> {
        val items = theme.getElementsByTagName("item")
        return (0 until items.length).map { items.item(it) as Element }
            .associate { it.getAttribute("name") to it.textContent.trim() }
    }

    private val mainRoot: File
        get() {
            val root = File(System.getProperty("gatepath.repo.root") ?: System.getProperty("user.dir"))
            return generateSequence(root.absoluteFile) { it.parentFile }
                .map { it.resolve("android/app/src/main") }
                .first { it.isDirectory }
        }
}
