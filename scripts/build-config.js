// Generates static/config.js during Vercel build from BACKEND_URL
const fs = require("fs");
const path = require("path");

const raw = (process.env.BACKEND_URL || "").trim().replace(/\/+$/, "");
const apiBase = raw;
const wsBase = raw ? raw.replace(/^http/i, "ws") : "";

const outPath = path.join(__dirname, "..", "static", "config.js");
const content = `window.NETCHAT = ${JSON.stringify({ API_BASE: apiBase, WS_BASE: wsBase })};\n`;
fs.writeFileSync(outPath, content, "utf8");
console.log("Wrote static/config.js:", { API_BASE: apiBase, WS_BASE: wsBase });
