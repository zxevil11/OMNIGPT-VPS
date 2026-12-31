import { OmniGPT } from "../index.mjs";

const ai = new OmniGPT({
  baseURL: process.env.OMNIGPT_BASE_URL || "http://127.0.0.1:8000",
  apiKey: process.env.OMNIGPT_API_KEY || "sk-omni_your_key_here",
});

// Send 3 parallel requests at the exact same time -> handled by parallel worker tabs!
const t0 = Date.now();
const [r1, r2, r3] = await Promise.all([
  ai.chat("Reply with 1 short sentence about space."),
  ai.chat("Reply with 1 short sentence about JavaScript."),
  ai.chat("Reply with 1 short sentence about coffee."),
]);

console.log(`[1] ${r1.worker} (${r1.latencyMs}ms):`, r1.text);
console.log(`[2] ${r2.worker} (${r2.latencyMs}ms):`, r2.text);
console.log(`[3] ${r3.worker} (${r3.latencyMs}ms):`, r3.text);
console.log(`\nTotal wall time for all 3 parallel requests: ${((Date.now() - t0) / 1000).toFixed(2)}s`);
