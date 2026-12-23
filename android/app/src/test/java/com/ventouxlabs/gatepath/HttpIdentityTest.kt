package com.ventouxlabs.gatepath

import com.sun.net.httpserver.HttpServer
import com.ventouxlabs.gatepath.network.GENERIC_USER_AGENT
import com.ventouxlabs.gatepath.network.HttpFetcher
import com.ventouxlabs.gatepath.network.PortalProbe
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Test
import java.io.File
import java.net.InetAddress
import java.net.InetSocketAddress
import java.util.concurrent.CopyOnWriteArrayList

class HttpIdentityTest {

    @Test
    fun `the probe and the diagnostics send the generic user agent`() {
        val seen = CopyOnWriteArrayList<String?>()
        val server = HttpServer.create(InetSocketAddress(InetAddress.getLoopbackAddress(), 0), 0)
        server.createContext("/") { exchange ->
            seen += exchange.requestHeaders.getFirst("User-Agent")
            exchange.sendResponseHeaders(204, -1)
            exchange.close()
        }
        server.start()
        try {
            val url = "http://127.0.0.1:${server.address.port}/generate_204"
            runBlocking {
                PortalProbe().probe(network = null, testUrl = url)
                HttpFetcher().fetch(network = null, url = url)
            }
        } finally {
            server.stop(0)
        }
        assertEquals(listOf<String?>(GENERIC_USER_AGENT, GENERIC_USER_AGENT), seen)
    }

    /** Android's default names the phone model, so a connection added later must not go around the helper. */
    @Test
    fun `connections are opened only by openGatepathConnection`() {
        val root = generateSequence(File(System.getProperty("gatepath.repo.root") ?: ".").absoluteFile) { it.parentFile }
            .map { File(it, "android/app/src/main/java") }
            .first { it.isDirectory }
        val opens = Regex("""\.(openConnection|openStream)\(""")
        val files = root.walkTopDown().filter { it.extension == "kt" }.filter { file ->
            file.readLines().any { line -> !line.trim().startsWith("*") && !line.trim().startsWith("//") && opens.containsMatchIn(line) }
        }.map { it.name }.toList()
        assertEquals(listOf("HttpIdentity.kt"), files)
    }
}
