# NetChat — ১০ মিনিটের প্রেজেন্টেশন স্ক্রিপ্ট ও সম্পূর্ণ নেটওয়ার্কিং ডকুমেন্টেশন

> [!TIP]
> **ম্যামকে বোঝানোর টিপস:** পুরো প্রেজেন্টেশনটা **১০ মিনিটের** মধ্যে সুন্দরভাবে ভাগ করা আছে। প্রতিটি সেকশনে লেখা আছে **কী বলবেন**, **কেন এই নেটওয়ার্কিং কনসেপ্টটা ইউজ করেছেন**, আর ম্যাম কোড দেখতে চাইলে **কোন ফোল্ডার -> কোন ফাইল -> ঠিক কোন লাইনে** যাবেন।

---

## ১. প্রজেক্ট ওভারভিউ ও টেক স্ট্যাক (এক নজরে)

**NetChat** হলো একটি Full-Stack Real-Time Messaging ও Networking Demonstration অ্যাপ্লিকেশন। এর সবচেয়ে ইউনিক দিক হলো—**দুই ধরনের সম্পূর্ণ ভিন্ন ক্লায়েন্ট** একসাথে **একটা কমন সেন্ট্রাল সার্ভার (`ChatHub`)**-এর মাধ্যমে রিয়েল-টাইমে চ্যাট করতে পারে:
1. **Browser Client** — FastAPI WebSocket (`Port 8000`, `asyncio`) দিয়ে কানেক্ট হয়।
2. **Raw TCP Terminal Client** — Python `socket` + `threading` (`Port 55555`) দিয়ে কানেক্ট হয়।

```mermaid
flowchart LR
  B["Browser Client (HTML/CSS/JS)"] -- "HTTPS / WSS (Port 8000)" --> F["FastAPI + Uvicorn (asyncio)"]
  T["Terminal TCP Client (Python socket)"] -- "Raw TCP Stream (Port 55555)" --> S["TCP Server (socket + threading)"]
  F -- "call_soon_threadsafe" --> H["Shared ChatHub (threading.Lock)"]
  S -- "Thread-safe calls" --> H
  H --> D["SQLite (Local) / Neon Postgres (Cloud)"]
  H --> U["uploads/ (Chunked Files + Range 206)"]
  H --> L["Admin Panel, Dashboard & Network Lab"]
```

### ব্যবহৃত টেকনোলজি (Tech Stack)
- **Backend:** Python 3.11+, FastAPI, Uvicorn, Python `socket` + `threading`, `cryptography` (ECDH, RSA, AES-GCM, HKDF), `argon2-cffi`, `psutil`.
- **Database:** Local-এ **SQLite (`sqlite3`)**, Cloud-এ **Neon PostgreSQL (`psycopg_pool`)** — একই কোডবেস দুটোতেই চলে।
- **Frontend:** Pure Vanilla **HTML5, CSS3, ES6 JavaScript** (কোনো React/build step নেই; WebCrypto API, IndexedDB, MediaRecorder, Web Audio API)।
- **Deployment:** Frontend **Vercel**-এ, Backend **Render**-এ, Database **Neon**-এ, আর Raw TCP ডেমো ল্যাপটপ থেকে **ngrok TCP tunnel** দিয়ে।
- **Testing:** `pytest` (৪৭টি অটোমেটেড টেস্ট) + ব্রাউজার WebCrypto ইন্টারঅপ টেস্ট পেজ।

---

## ২. মিনিট ধরে ১০ মিনিটের প্রেজেন্টেশন স্ক্রিপ্ট (ম্যামকে যেভাবে বলবেন)

### ⏱️ মিনিট ০:০০ – ১:০০ | প্রজেক্ট ইন্ট্রো ও আর্কিটেকচার
**কী বলবেন:**
> *"আসসালামু আলাইকুম ম্যাম। আমার প্রজেক্টের নাম **NetChat**। এটি একটি রিয়েল-টাইম মেসেজিং অ্যাপ্লিকেশন, যেখানে আমরা Computer Networks-এর কোর কনসেপ্টগুলো—যেমন TCP Socket Programming, Message Framing, WebSocket vs HTTP, Two-Layer Encryption (E2EE), CRC32 Error Detection, Flow Control, Chunked File Transfer with ACK/Retry, Heartbeat, এবং Live Network Lab—সবকিছু প্র্যাকটিক্যালি ইমপ্লিমেন্ট করেছি।*
> *এখানে ব্রাউজার ক্লায়েন্ট (WebSocket, Port 8000) এবং টার্মিনাল ক্লায়েন্ট (Raw TCP, Port 55555) দুজনেই একটি শেয়ার্ড `ChatHub`-এর মাধ্যমে একে অপরের সাথে মেসেজ করতে পারে।"*

- **কোড দেখাতে চাইলে:** [app/hub.py](file:///c:/Users/ASUS/Desktop/CN/app/hub.py#L58) (`class ChatHub`, যেখানে `threading.Lock` দিয়ে TCP থ্রেড আর FastAPI `asyncio`-র শেয়ার্ড স্টেট সেফ রাখা হয়েছে)।

---

### ⏱️ মিনিট ১:০০ – ২:৩০ | Raw TCP Socket, Threading vs Asyncio এবং Message Framing
**কী বলবেন:**
> *"ম্যাম, আমাদের TCP সার্ভারটি সম্পূর্ণ লো-লেভেল Python `socket` লাইব্রেরি দিয়ে বানানো। এখানে প্রতিটি সকেট সিস্টেম কল—`socket(AF_INET, SOCK_STREAM)`, `setsockopt(SO_REUSEADDR)`, `bind()`, `listen(BACKLOG)`, `accept()`, `recv()`, `sendall()`, এবং `close()`—আলাদাভাবে লগ করা হয় এবং আমাদের **/lifecycle** পেজে লাইভ দেখা যায়।*
> *TCP হলো একটি **Byte Stream** (মেসেজ বাউন্ডারি থাকে না)। তাই এক `recv()`-এ দুটো মেসেজ একসাথে আসতে পারে, অথবা একটি বাংলা অক্ষর (UTF-8-এ ৩ বাইট) মাঝখান থেকে ভেঙে দুই `recv()`-এ আসতে পারে। এটা সলভ করতে আমরা **Newline-delimited JSON Framing (`LineBuffer`)** বানিয়েছি—আগে পুরো `\n` পর্যন্ত বাইট জমিয়ে তারপর UTF-8 ডিকোড করি।"*

**নেটওয়ার্কিং কনসেপ্ট, কেন ইউজ করা হয়েছে ও কোড লোকেশন:**
| কনসেপ্ট | কেন ইউজ করা হয়েছে? | ফোল্ডার / ফাইল ও এক্স্যাক্ট লাইন |
|---|---|---|
| **IPv4 + TCP Socket** (`AF_INET`, `SOCK_STREAM`) | রিলায়েবল, ইন-অর্ডার ডেলিভারির জন্য | [app/tcp_server.py](file:///c:/Users/ASUS/Desktop/CN/app/tcp_server.py#L270) |
| **SO_REUSEADDR** | সার্ভার রিস্টার্ট করলে `TIME_WAIT` পোর্ট সাথে সাথে রিইউজ করতে | [app/tcp_server.py](file:///c:/Users/ASUS/Desktop/CN/app/tcp_server.py#L274) |
| **bind() & listen(BACKLOG)** | নির্দিষ্ট IP:Port-এ বাউন্ড করা ও ইনকামিং SYN/Accept Queue লিমিট সেট করা | [app/tcp_server.py](file:///c:/Users/ASUS/Desktop/CN/app/tcp_server.py#L277-L281) |
| **accept() + Thread-per-client** | প্রতিটি TCP ক্লায়েন্ট আলাদা daemon থ্রেডে হ্যান্ডেল করা যাতে একজন ব্লক করলে অন্যজন না আটকায় | [app/tcp_server.py](file:///c:/Users/ASUS/Desktop/CN/app/tcp_server.py#L288-L290) |
| **recv() & sendall()** | TCP স্ট্রিম থেকে বাইট পড়া ও পুরো বাফার গ্যারান্টিসহ পাঠানো | [app/tcp_server.py](file:///c:/Users/ASUS/Desktop/CN/app/tcp_server.py#L126) ও [L76](file:///c:/Users/ASUS/Desktop/CN/app/tcp_server.py#L76) |
| **Message Framing (`LineBuffer`)** | TCP byte-stream থেকে পুরো JSON লাইন আলাদা করা ও বাংলা UTF-8 ভাঙা আটকানো | [app/protocol.py](file:///c:/Users/ASUS/Desktop/CN/app/protocol.py#L92-L120) |
| **Threading ↔ Asyncio Bridge** | TCP থ্রেড থেকে FastAPI WebSocket-এ সেফলি ডেটা পুশ করা (`call_soon_threadsafe`) | [app/main.py](file:///c:/Users/ASUS/Desktop/CN/app/main.py#L2345) ও [L2455](file:///c:/Users/ASUS/Desktop/CN/app/main.py#L2455) |

---

### ⏱️ মিনিট ২:৩০ – ৪:০০ | 1-to-1 DM, Group Chat, Presence, Ticks ও Offline Delivery
**কী বলবেন:**
> *"এখন আসি মূল মেসেজিং ফিচারে। ইউজাররা অ্যাকাউন্ট তৈরি করে লগইন করে (**Argon2** পাসওয়ার্ড হ্যাশিং ও **Bearer Token** সেশন অথেনটিকেশন; WebSocket কানেক্ট হওয়ার পর প্রথম মেসেজেই `{"type":"auth","token":"..."}` পাঠায়—URL-এ টোকেন রাখা হয় না)।*
> *আমাদের অ্যাপে **1-to-1 DM**, **Group Chat**, **Contacts + Private Nickname**, **QR Code Invite & Scan**, **Blocking**, **Reply**, **Edit/Delete (for me / for everyone)**, এবং **Emoji Reactions** আছে।*
> *প্রতিটি মেসেজে WhatsApp-এর মতো **৩টি টিক স্টেট** আছে—**Single tick (Sent)** মানে সার্ভারে সেভ হয়েছে, **Double tick (Delivered)** মানে রিসিভারের অনলাইন সেশনে পৌঁছেছে বা অফলাইন থেকে এসে রিসিভ করেছে, আর **Blue double tick (Read)** মানে রিসিভার চ্যাট ওপেন করে পড়েছে। রিকানেক্টে ডুপ্লিকেট মেসেজ ঠেকাতে আমরা `client_msg_id` দিয়ে **Idempotency** এনশিওর করেছি।"*

- **1-to-1 কনভারসেশনে কোন নেটওয়ার্ক ইউজ করা হয়েছে ও কেন?**
  - **Application Layer:** Persistent **WebSocket** (`ws://` / `wss://`, Full-Duplex) এবং Raw **TCP** (`Port 55555`)। HTTP polling-এর বদলে WebSocket ইউজ করা হয়েছে যাতে প্রতি মেসেজে নতুন TCP handshake ও HTTP header overhead না লাগে এবং সার্ভার সাথে সাথে রিয়েল-টাইমে মেসেজ, টাইপিং ইন্ডিকেটর, প্রেজেন্স আর ডেলিভারি টিক পুশ করতে পারে।
  - **কোড লোকেশন:**
    - মেসেজ রাউটিং, টিক ও অফলাইন ডেলিভারি: [app/hub.py](file:///c:/Users/ASUS/Desktop/CN/app/hub.py#L1585) (`_handle_msg_send`) ও [app/hub.py](file:///c:/Users/ASUS/Desktop/CN/app/hub.py#L1829) (`_handle_msg_edit`)
    - WebSocket এন্ডপয়েন্ট: [app/main.py](file:///c:/Users/ASUS/Desktop/CN/app/main.py#L2455) (`@app.websocket("/ws")`)

---

### ⏱️ মিনিট ৪:০০ – ৬:০০ | Two-Layer Encryption (Layer 1 Transport + Layer 2 DM E2EE)
**কী বলবেন:**
> *"ম্যাম, সিকিউরিটির জন্য আমাদের প্রজেক্টে **দুই লেয়ারের এনক্রিপশন** আছে:*
> *১. **Layer 1 (Transport Encryption):** ব্রাউজারের জন্য **TLS/WSS**, আর Raw TCP ক্লায়েন্টের জন্য **RSA-2048 OAEP** (শুধু সেশন-কি এক্সচেঞ্জের জন্য) + **AES-256-GCM** (প্রতি মেসেজে নতুন ১২-বাইট Nonce)। এতে ওয়্যারে কেউ স্নিফ করতে পারে না, তবে সার্ভার এটা ডিক্রিপ্ট করতে পারে।*
> *২. **Layer 2 (1-to-1 DM End-to-End Encryption):** ডাইরেক্ট মেসেজে যেন **সার্ভার বা ডেটাবেস অ্যাডমিনও মেসেজ পড়তে না পারে**, সেজন্য আমরা **ECDH P-256 + HKDF-SHA-256 + AES-256-GCM** দিয়ে **Per-Message Ratchet-Lite** ইমপ্লিমেন্ট করেছি:*
> - *দুই ইউজারের প্রাইভেট ও পাবলিক কি দিয়ে শেয়ার্ড সিক্রেট তৈরি হয় (`ECDH`), তা থেকে `HKDF` দিয়ে রুট-কি ও আলাদা সেন্ড/রিসিভ চেইন-কি তৈরি হয়।*
> - *প্রতিটি মেসেজের পর চেইন-কি র‍্যাচেট হয়ে নতুন `messageKey` বানায় এবং পুরনো কি ডিলিট হয়ে যায় (Forward Secrecy within session)।*
> - *প্রতি মেসেজে **AAD** (`conv_id:sender_id:n:client_msg_id`) যুক্ত থাকে, ফলে কেউ ciphertext কপি করে অন্য চ্যাটে রিপ্লে করতে পারে না।*
> - *MITM অ্যাটাক চেক করতে **Safety Number (12×5 digits)** ও **QR Scan Verification** আছে।*
> - *ব্রাউজারে প্রাইভেট কি কখনো `localStorage`-এ রাখা হয় না—**PBKDF2 (600,000 iterations) + AES-GCM** দিয়ে ব্যাকআপ করে **Non-extractable CryptoKey** হিসেবে **IndexedDB**-তে রাখা হয়।*
> - *সততার সাথে বললে: এটা শিক্ষামূলক Ratchet-Lite (পূর্ণ Signal Double Ratchet নয়, অর্থাৎ static identity key থাকায় post-compromise security নেই)।"*

**লাইভ প্রুফ (ডেমোতে দেখাবেন):**
1. চ্যাটের যেকোনো মেসেজে ক্লিক করে **Packet Journey** খুলে Plaintext বনাম Wire Ciphertext দেখান।
2. টার্মিনালে `python tools/show_db_messages.py` চালিয়ে ম্যামকে দেখান ডেটাবেসে `text: None` এবং শুধু `envelope` (ciphertext) সেভ আছে!

**কোড লোকেশন (Encryption):**
| এনক্রিপশন অংশ | কেন ইউজ করা হয়েছে? | ফোল্ডার / ফাইল ও এক্স্যাক্ট লাইন |
|---|---|---|
| **Layer 1: RSA-OAEP + AES-256-GCM** | TCP ক্লায়েন্ট ও সার্ভারের মধ্যে ট্রান্সপোর্ট এনক্রিপশন | [app/crypto.py](file:///c:/Users/ASUS/Desktop/CN/app/crypto.py#L88-L115) |
| **Layer 2 (Browser): ECDH + HKDF + Ratchet** | ব্রাউজারে DM E2EE এনক্রিপ্ট/ডিক্রিপ্ট | [static/js/e2ee.js](file:///c:/Users/ASUS/Desktop/CN/static/js/e2ee.js#L108-L155) |
| **Layer 2 (Browser): Key Backup (PBKDF2)** | নতুন ডিভাইসে পাসওয়ার্ড দিয়ে প্রাইভেট কি রিস্টোর | [static/js/e2ee.js](file:///c:/Users/ASUS/Desktop/CN/static/js/e2ee.js#L162) |
| **Layer 2 (Browser): Safety Number (12×5)** | MITM ভেরিফিকেশন | [static/js/e2ee.js](file:///c:/Users/ASUS/Desktop/CN/static/js/e2ee.js#L55) |
| **Non-extractable IndexedDB KeyStore** | XSS থেকে প্রাইভেট কি সুরক্ষিত রাখা | [static/js/keystore.js](file:///c:/Users/ASUS/Desktop/CN/static/js/keystore.js#L1-L90) |
| **Layer 2 (Python TCP Client Interop)** | টার্মিনাল ও ব্রাউজারের মধ্যে bit-for-bit E2EE ইন্টারঅপ | [clients/tcp_client.py](file:///c:/Users/ASUS/Desktop/CN/clients/tcp_client.py#L91-L195) |
| **Key Upload / Fetch / Key-Change Alert** | পাবলিক কি ডিস্ট্রিবিউশন ও কি বদলালে সিস্টেম ওয়ার্নিং | [app/main.py](file:///c:/Users/ASUS/Desktop/CN/app/main.py#L890-L955) ও [app/hub.py](file:///c:/Users/ASUS/Desktop/CN/app/hub.py#L1380) |
| **DB Ciphertext Proof Script** | ডেটাবেসে প্লেইনটেক্সট নেই তা লাইভ প্রমাণ করা | [tools/show_db_messages.py](file:///c:/Users/ASUS/Desktop/CN/tools/show_db_messages.py#L1-L67) |

---

### ⏱️ মিনিট ৬:০০ – ৭:৩০ | Error Detection (CRC32), Flow Control, Chunked File Transfer & Voice Messages
**কী বলবেন:**
> *"ম্যাম, ডেটা ইন্টেগ্রিটি আর নেটওয়ার্ক কন্ট্রোলের জন্য আমরা ৪টি মূল মেকানিজম বানিয়েছি:*
> *১. **Error Detection (CRC32):** প্রতিটি চ্যাট মেসেজ ও ফাইল চাঙ্কে **CRC32 Checksum** পাঠানো হয়। বিট করাপ্ট হলে সার্ভার মেসেজ ড্রপ করে বা ফাইল চাঙ্কে `ok: false` পাঠিয়ে রিট্রাই করায়।*
> *২. **Flow Control / Rate Limiting (Token Bucket):** স্প্যাম বা ফ্লাডিং আটকাতে প্রতিটি ক্লায়েন্টের জন্য আলাদা **Token Bucket** (ডিফল্ট ৫ মেসেজ/সেকেন্ড, বার্স্ট ১০) আছে।*
> *৩. **Chunked File Transfer (Stop-and-Wait ARQ):** ছবি, ভিডিও, PDF বা ডকুমেন্ট ৮ KB চাঙ্কে ভেঙে পাঠানো হয়। প্রতিটি চাঙ্কে **CRC32 + Sequence Number + ২ সেকেন্ড Timeout ACK + সর্বোচ্চ ৩ বার Retry** চলে। শেষে পুরো ফাইলের **SHA-256** ভেরিফাই করা হয় এবং **Magic-Byte MIME Sniffing** দিয়ে ফাইল টাইপ চেক করা হয় (SVG/HTML কখনো inline সার্ভ হয় না)। ডাউনলোডের সময় **HTTP `Range` হেডার (`206 Partial Content`)** সাপোর্ট আছে যাতে ভিডিও/অডিও স্ক্রাব (seek) করা যায়, আর `<img>`/`<video>`-এর জন্য **৬০ সেকেন্ডের Signed URL** ইস্যু হয়।*
> *৪. **Voice Messages:** `MediaRecorder` দিয়ে Opus অডিও রেকর্ড করে একই চাঙ্কড প্রোটোকলে আপলোড হয়, আর প্লেয়ারে **৪০-বারের Web Audio API Waveform**, স্ক্রাবিং ও `1x / 1.5x / 2x` স্পিড কন্ট্রোল আছে।"*

**কোড লোকেশন:**
| কনসেপ্ট | ফোল্ডার / ফাইল ও এক্স্যাক্ট লাইন |
|---|---|
| **CRC32 Checksum (Server & Client)** | [app/protocol.py](file:///c:/Users/ASUS/Desktop/CN/app/protocol.py#L58) ও [static/js/attachments.js](file:///c:/Users/ASUS/Desktop/CN/static/js/attachments.js#L28) |
| **Token Bucket Rate Limiter** | [app/ratelimit.py](file:///c:/Users/ASUS/Desktop/CN/app/ratelimit.py#L13-L35) |
| **Chunked Upload Receiver + Byte Rate Limit + SHA-256** | [app/filetransfer.py](file:///c:/Users/ASUS/Desktop/CN/app/filetransfer.py#L213-L485) |
| **Magic-Byte MIME Sniffing (No Inline SVG/HTML)** | [app/filetransfer.py](file:///c:/Users/ASUS/Desktop/CN/app/filetransfer.py#L86-L154) |
| **Protected Download + Signed URL + HTTP Range 206** | [app/main.py](file:///c:/Users/ASUS/Desktop/CN/app/main.py#L1394-L1525) |
| **Browser Upload Queue + Progress Ring + Voice Recorder** | [static/js/attachments.js](file:///c:/Users/ASUS/Desktop/CN/static/js/attachments.js#L771) ও [L243](file:///c:/Users/ASUS/Desktop/CN/static/js/attachments.js#L243) |

---

### ⏱️ মিনিট ৭:৩০ – ৯:০০ | Heartbeat, Admin Panel ও Interactive Network Lab
**কী বলবেন:**
> *"নেটওয়ার্কে যদি কোনো ক্লায়েন্টের তার খুলে যায় (half-open connection), সার্ভার সেটা বোঝার জন্য ব্যাকগ্রাউন্ড থ্রেডে **Heartbeat (`ping`/`pong`)** চালায়। এতে প্রতিটি ক্লায়েন্টের **RTT Latency (ms)** মাপা হয় এবং ৩০ সেকেন্ড রেসপন্স না এলে অটোমেটিক ডিসকানেক্ট করা হয়।*
> *এছাড়াও ডেমোর জন্য অ্যাডমিন প্যানেলের ভেতরে আমাদের ৪টি ডেডিকেটেড নেটওয়ার্কিং ভিজ্যুয়ালাইজেশন টুল আছে:*
> 1. **`/lifecycle`:** লাইভ TCP Socket সিস্টেম কল ট্র্যাকার ও UTF-8 বাইট কাউন্টার (বাংলা ১ অক্ষর = ৩ বাইট)।
> 2. **`/dashboard`:** প্রতিটি কানেকশনের Bytes In/Out, RTT Latency ও সার্ভার লগ।
> 3. **`/network-lab`:**
>    - **TCP 3-Way Handshake Lab:** রিয়েল লোকালহোস্ট কানেক্ট প্রোব + SYN/SYN-ACK/ACK স্টেট অ্যানিমেশন।
>    - **WebSocket 101 Upgrade Inspector:** `Sec-WebSocket-Key` -> `Sec-WebSocket-Accept` (SHA-1 + GUID) ও **HTTP vs WebSocket** ল্যাটেন্সি কম্প্যারিজন।
>    - **Backlog Queue Lab:** আলাদা টেম্পোরারি সকেটে `listen(backlog)` কিউ ফুল হওয়ার অ্যানিমেশন।
>    - **Ethernet / IP / TCP Frame Viewer:** রিয়েল সার্ভার MAC, IP, Gateway ও ARP lookup (`arp -a`)।
>    - **OS Network Tools:** Whitelisted `ipconfig`/`arp`/`route`/`netstat`/`ping`/`tracert` (কমান্ড ইনজেকশন প্রোটেকশনসহ `shell=False`)।
> 4. **`/admin`:** Role-based Admin & Moderator প্যানেল (Kick, Ban, Mute, Word Filter, Immutable Audit Log—সব চেক সার্ভার-সাইডে)।"*

**কোড লোকেশন:**
| ফিচার / ল্যাব | ফোল্ডার / ফাইল ও এক্স্যাক্ট লাইন |
|---|---|
| **Heartbeat Ping/Pong + Timeout** | [app/hub.py](file:///c:/Users/ASUS/Desktop/CN/app/hub.py#L1280) |
| **Live Byte & Latency Stats** | [app/netstats.py](file:///c:/Users/ASUS/Desktop/CN/app/netstats.py#L22) |
| **Socket Lifecycle Event Bus** | [app/events.py](file:///c:/Users/ASUS/Desktop/CN/app/events.py#L32) |
| **TCP Handshake Probe & WS 101 Upgrade** | [app/main.py](file:///c:/Users/ASUS/Desktop/CN/app/main.py#L1170-L1214) |
| **Backlog Queue Lab (Isolated Socket)** | [app/backlog_lab.py](file:///c:/Users/ASUS/Desktop/CN/app/backlog_lab.py) ও [app/main.py](file:///c:/Users/ASUS/Desktop/CN/app/main.py#L1256) |
| **Ethernet Frame Info & OS Network Tools** | [app/nettools.py](file:///c:/Users/ASUS/Desktop/CN/app/nettools.py) ও [app/main.py](file:///c:/Users/ASUS/Desktop/CN/app/main.py#L1215-L1330) |
| **Security Headers (CSP, nosniff) & CORS** | [app/main.py](file:///c:/Users/ASUS/Desktop/CN/app/main.py#L354-L380) |

---

### ⏱️ মিনিট ৯:০০ – ১০:০০ | Deployment, Testing ও সমাপ্তি
**কী বলবেন:**
> *"সবশেষে ম্যাম, আমাদের প্রজেক্টটি প্রোডাকশন-রেডিভাবে ডিপ্লয় করার উপযোগী—Static Frontend **Vercel**-এ, FastAPI Backend **Render**-এ (WebSocket + REST, ১টা ওয়ার্কার কারণ ইন-মেমরি `ChatHub`), আর পার্সিস্টেন্ট ডেটাবেস **Neon PostgreSQL**-এ। আর Raw TCP সার্ভার (Port 55555) ল্যাপটপ থেকে `ngrok tcp 55555` দিয়ে পাবলিকলি ডেমো করা যায়।*
> *পুরো প্রজেক্টে **৪৭টি অটোমেটেড `pytest` টেস্ট** আছে (protocol, crypto, CRC, rate limit, hub, attachments/Range 206, accounts, messaging, E2EE server privacy এবং Python ↔ Browser interop vectors) এবং ব্রাউজার টেস্ট পেজ `/static/tests/e2ee-test.html` আছে। ধন্যবাদ ম্যাম!"*

---

## ৩. ম্যামকে কোড দেখানোর কুইক-জাম্প চিটশিট (ফোল্ডার -> ফাইল -> লাইন)

| ম্যাম যদি জানতে চান... | সরাসরি যে ফাইল ও লাইনে যাবেন |
|---|---|
| `socket`, `bind`, `listen`, `accept` কোথায়? | [app/tcp_server.py](file:///c:/Users/ASUS/Desktop/CN/app/tcp_server.py#L270-L290) |
| `recv`, `sendall`, `close` কোথায়? | [app/tcp_server.py](file:///c:/Users/ASUS/Desktop/CN/app/tcp_server.py#L76), [L102](file:///c:/Users/ASUS/Desktop/CN/app/tcp_server.py#L102), [L126](file:///c:/Users/ASUS/Desktop/CN/app/tcp_server.py#L126) |
| TCP Message Framing (`LineBuffer`) কোথায়? | [app/protocol.py](file:///c:/Users/ASUS/Desktop/CN/app/protocol.py#L92) |
| CRC32 Error Detection কোথায়? | [app/protocol.py](file:///c:/Users/ASUS/Desktop/CN/app/protocol.py#L58) |
| Token Bucket Rate Limit কোথায়? | [app/ratelimit.py](file:///c:/Users/ASUS/Desktop/CN/app/ratelimit.py#L13-L35) |
| RSA + AES (Layer 1) কোথায়? | [app/crypto.py](file:///c:/Users/ASUS/Desktop/CN/app/crypto.py#L88-L115) |
| ECDH + HKDF + Ratchet E2EE (Layer 2) কোথায়? | Browser: [static/js/e2ee.js](file:///c:/Users/ASUS/Desktop/CN/static/js/e2ee.js#L108-L155) \| TCP: [clients/tcp_client.py](file:///c:/Users/ASUS/Desktop/CN/clients/tcp_client.py#L91-L195) |
| Chunked File Transfer + MIME Sniffing কোথায়? | [app/filetransfer.py](file:///c:/Users/ASUS/Desktop/CN/app/filetransfer.py#L86-L154), [L225](file:///c:/Users/ASUS/Desktop/CN/app/filetransfer.py#L225), [L363](file:///c:/Users/ASUS/Desktop/CN/app/filetransfer.py#L363), [L431](file:///c:/Users/ASUS/Desktop/CN/app/filetransfer.py#L431) |
| HTTP Range (`206 Partial Content`) ও Signed URL কোথায়? | [app/main.py](file:///c:/Users/ASUS/Desktop/CN/app/main.py#L1394-L1525) |
| Heartbeat Ping/Pong ও Timeout কোথায়? | [app/hub.py](file:///c:/Users/ASUS/Desktop/CN/app/hub.py#L1280) |
| WebSocket Endpoint ও Origin Check কোথায়? | [app/main.py](file:///c:/Users/ASUS/Desktop/CN/app/main.py#L384) ও [L2455](file:///c:/Users/ASUS/Desktop/CN/app/main.py#L2455) |
| Database-এ শুধু Ciphertext আছে দেখানোর টুল | [tools/show_db_messages.py](file:///c:/Users/ASUS/Desktop/CN/tools/show_db_messages.py#L1-L67) |

---

## ৪. ম্যাম সম্ভাব্য যে প্রশ্নগুলো করতে পারেন (Viva Q&A)

1. **প্রশ্ন: TCP থাকতে WebSocket কেন ইউজ করলে?**
   - **উত্তর:** ব্রাউজার সিকিউরিটির কারণে সরাসরি Raw TCP সকেট ওপেন করতে পারে না। WebSocket প্রথমে একটি HTTP `Upgrade: websocket` (`101 Switching Protocols`) হ্যান্ডশেক করে তারপর একই TCP কানেকশনের ওপর ফুল-ডুপ্লেক্স বাই-ডাইরেকশনাল ডেটা পাঠায়। তাই ব্রাউজারের জন্য WebSocket আর টার্মিনালের জন্য Raw TCP ইউজ করেছি।
2. **প্রশ্ন: RSA দিয়ে সরাসরি মেসেজ এনক্রিপ্ট না করে AES কেন ইউজ করলে?**
   - **উত্তর:** RSA asymmetric encryption অনেক স্লো এবং ছোট ডেটা ব্লকের জন্য। তাই শুধু ছোট ৩২-বাইট AES সেশন-কি নিরাপদে এক্সচেঞ্জ করতে RSA-OAEP (বা E2EE-তে ECDH P-256) ইউজ করেছি, আর আসল মেসেজ ফাস্ট ও authenticated **AES-256-GCM** দিয়ে এনক্রিপ্ট করেছি।
3. **প্রশ্ন: TCP-তে আগে থেকেই checksum আছে, আবার Application Layer-এ CRC32 কেন দিলে?**
   - **উত্তর:** TCP checksum শুধু ১৬-বিটের এবং ট্রান্সপোর্ট লেয়ারে কাজ করে। আমরা Application Layer-এ ৩২-বিট CRC32 দিয়েছি যেন ডেমোতে ইচ্ছে করে একটি বিট করাপ্ট করে দেখাতে পারি যে অ্যাপ্লিকেশন কীভাবে করাপ্ট প্যাকেট ডিটেক্ট করে ড্রপ বা রিট্রাই করে।
4. **প্রশ্ন: `threading.Lock` কেন লাগল?**
   - **উত্তর:** Raw TCP সার্ভার প্রতিটি ক্লায়েন্টের জন্য আলাদা Python thread চালায়, আর FastAPI WebSocket চলে `asyncio` event loop-এ। দুজন একসাথে `ChatHub`-এর কমন ডিকশনারি (`_clients`, `_user_clients`, `_rooms`) মডিফাই করলে race condition হতো—তাই `threading.Lock` আর `loop.call_soon_threadsafe()` ইউজ করেছি।
5. **প্রশ্ন: ফাইল ডাউনলোডে `Range` হেডার (`206 Partial Content`) কেন দিয়েছ?**
   - **উত্তর:** বড় ভিডিও বা ভয়েস মেসেজে ইউজার মাঝখানে টেনে (scrub/seek) শুনতে চাইলে পুরো ফাইল আবার ডাউনলোড না করে ব্রাউজার `Range: bytes=start-end` পাঠায়; আমাদের সার্ভার ঠিক ওই বাইট রেঞ্জটুকুই `206 Partial Content` হিসেবে ফেরত দেয়।
6. **প্রশ্ন: E2EE চালু থাকলে সার্ভার বা অ্যাডমিন কি মেসেজ পড়তে পারবে?**
   - **উত্তর:** না। ডেটাবেসে `messages.text` থাকে `NULL` এবং শুধু `envelope` (ciphertext) থাকে। শুধুমাত্র কোনো ইউজার যদি মেসেজ রিপোর্ট করে এবং তার ডিভাইস থেকে ডিক্রিপ্টেড `evidence` পাঠায়, তখনই অ্যাডমিন রিপোর্ট প্যানেলে সেটা দেখতে পায়।
