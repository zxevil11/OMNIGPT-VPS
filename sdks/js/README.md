# OmniGPT JavaScript / TypeScript SDK (`omnigpt-sdk`)

Zero-dependency official JS/TS SDK for **Websites (Browser), React, Next.js, Node.js 18+, Bun, and Deno**.

## Install
```bash
# Option 1: Install directly from GitHub
npm install https://github.com/zxevil11/OMNIGPT-VPS.git

# Option 2: Or copy sdks/js/index.mjs straight into your website/project (0 dependencies!)
```

## Quick Start (Browser, React, Next.js, Node.js)
```js
import { OmniGPT } from "./sdks/js/index.mjs";

const ai = new OmniGPT({
  baseURL: "http://YOUR_VPS_IP:8000",
  apiKey: "sk-omni_your_generated_key",
});

const res = await ai.chat("Write a catchy tagline for a fitness app.");
console.log(res.text);
console.log(res.worker, res.latencyMs, res.rateLimit);
```

## Streaming
```js
for await (const chunk of ai.chatStream("Explain async/await in 3 lines.")) {
  process.stdout.write(chunk);
}
```

## Parallel Requests (Multi-Worker Pool)
```js
const [a, b, c] = await Promise.all([
  ai.chat("Summarize idea 1"),
  ai.chat("Summarize idea 2"),
  ai.chat("Summarize idea 3"),
]);
```

See [examples/website_chat_widget.html](./examples/website_chat_widget.html) for a ready-to-use website AI chat widget.
