import { defineConfig, type Plugin } from "vite";
import { viteSingleFile } from "vite-plugin-singlefile";

function panelContentSecurityPolicy(): Plugin {
  return {
    name: "panel-content-security-policy",
    enforce: "post",
    apply: "build",
    generateBundle: {
      order: "post",
      async handler(_options, bundle) {
        const panel = bundle["panel.html"];
        if (Object.keys(bundle).length !== 1 || panel?.type !== "asset" ||
            typeof panel.source !== "string") {
          this.error("Expected one self-contained panel.html asset.");
        }
        const hashes = { script: [] as string[], style: [] as string[] };
        const blocks = /<(script|style)\b([^>]*)>([\s\S]*?)<\/\1>/g;
        for (const [, tag, attributes, content] of panel.source.matchAll(blocks)) {
          if (/\bsrc\s*=/.test(attributes)) {
            this.error("The panel must inline every script and style.");
          }
          const bytes = new TextEncoder().encode(content.replace(/\r\n?/g, "\n"));
          const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
          const base64 = btoa(String.fromCharCode(...digest));
          hashes[tag === "script" ? "script" : "style"].push("'sha256-" + base64 + "'");
        }
        if (!hashes.script.length || !hashes.style.length) {
          this.error("The panel script and stylesheet were not inlined.");
        }
        const csp = [
          "default-src 'none'",
          "script-src " + hashes.script.join(" "),
          "style-src " + hashes.style.join(" "),
          "base-uri 'none'",
          "form-action 'none'",
        ].join("; ");
        panel.source = panel.source.replace(
          /<head>/i,
          (head) => head + '\n    <meta http-equiv="Content-Security-Policy" content="' + csp + '">',
        );
      },
    },
  };
}

export default defineConfig({
  plugins: [viteSingleFile(), panelContentSecurityPolicy()],
  publicDir: false,
  build: {
    outDir: "../src/zed_runner_mcp/assets",
    emptyOutDir: false,
    modulePreload: false,
    target: "es2022",
    rollupOptions: { input: "panel.html" },
  },
});
