import { transform } from "../src/serve.js";

export default {
  async test() {
    const label = "example";
    const prefix = `https://static.anp2.com/example/docs/`;
    const markup = `<!doctype html><html><head><base href="/docs/">
<link rel="stylesheet" href="style.css?v=1&amp;x=2#c">
<link rel="modulepreload" href="module.mjs"><link rel="preload" as="image" imagesrcset="cover.png 1x, large.png 2x">
<link rel="preload" as="font" href="font.woff2"><meta property="og:image" content="/docs/large.png">
<link rel="icon" href="cover.png"><link rel="manifest" href="../app.webmanifest">
<style>div { background: url(cover.png) }</style><script type="module">import('./module.mjs')</script>
</head><body><img src="/docs/cover.png" srcset="data:image/png,a,b 1x, large.png?v=2#part 2x">
<source srcset="large.png 2x"><video poster="cover.png" src="clip.mp4"></video><audio src="sound.ogg"></audio>
<video crossorigin="anonymous"><source src="clip.webm#t=10"><track src="./captions.vtt?lang=en"></video>
<script type="module" src="module.mjs"></script><a href="/about.html">About</a><a href="#part">Part</a>
<img src="missing.png"><img src="//cdn.test/cover.png"><img src="data:image/gif;base64,a">
<img style="background-image:url(cover.png)" src="?same"></body></html>`;
    const paths = ["style.css", "module.mjs", "cover.png", "large.png", "font.woff2", "clip.mp4", "sound.ogg",
      "clip.webm", "captions.vtt"];
    const result = await transform(new Response(markup), new URL(`https://${label}.anp2.com/elsewhere/`),
      label, "original", "<Example>", "a".repeat(64),
      new Set(["app.webmanifest", ...paths.map(path => `docs/${path}`)])).text();
    const expected = [
      `${prefix}module.mjs" crossorigin="anonymous"`, `${prefix}font.woff2" crossorigin="anonymous"`,
      `${prefix}cover.png 1x, ${prefix}large.png 2x`, `content="${prefix}large.png"`,
      `data:image/png,a,b 1x, ${prefix}large.png?v=2#part 2x`, `src="${prefix}cover.png"`,
      `poster="${prefix}cover.png" src="${prefix}clip.mp4"`, `src="${prefix}sound.ogg"`, "src=\"missing.png\"",
      `<source src="${prefix}clip.webm#t=10">`, `<track src="${prefix}captions.vtt?lang=en">`,
      `href="/about.html"`, `href="#part"`, `import('./module.mjs')`, "background: url(cover.png)",
      `rel="icon" href="${prefix}cover.png"`, `rel="manifest" href="https://static.anp2.com/example/app.webmanifest"`,
      'src="//cdn.test/cover.png"', 'src="data:image/gif;base64,a"', 'src="?same"',
      'style="background-image:url(cover.png)"', '<base href="/docs/">',
      'href="https://anp2.com/a/original/">profile</a>', "https://publish.anp2.com/report/example",
      "aaaaaaaaaaaa", "&lt;Example&gt;", "not an official ANP2 page",
    ];
    for (const fragment of expected) {
      if (!result.includes(fragment)) throw new Error(`Missing ${fragment} in ${result}`);
    }
    if (!result.replaceAll("&amp;", "&").includes(`${prefix}style.css?v=1&x=2#c`))
      throw new Error(`Query or fragment changed in ${result}`);
    if (result.split('aria-label="Site publisher"').length !== 2 || !/<body[^>]*><div aria-hidden="true"/.test(result))
      throw new Error("Expected one notice right after the opening body tag");
    const fragment = await transform(new Response('<base href="https://elsewhere.test/"><img src="cover.png">'),
      new URL("https://example.anp2.com/docs/"), label, "original", "Sample", "a".repeat(64),
      new Set(["docs/cover.png"])).text();
    if (!fragment.includes(`src="${prefix}cover.png"`) || !fragment.endsWith("</aside>"))
      throw new Error("Expected document-relative rewriting and notice on an HTML fragment");
  },
};
