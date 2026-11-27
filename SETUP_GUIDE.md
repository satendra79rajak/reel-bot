# Autopilot Setup (PC band, phir bhi 12 reels roz)

Ye system GitHub ke free server par chalta hai. Har 15 minute me ek "tick" hota hai:
naye quotes banata hai, schedule bharta hai, jis reel ka time aa gaya use post karta hai,
Cloudinary se video delete karta hai, aur kuch gadbad ho to Telegram par bata deta hai.
Tumhara PC band rahe to bhi chalta hai.

## Pehle ye 3 cheezein
1. **Purani Gemini key revoke karo** (wo chat me aa gayi thi) aur Google AI Studio se nayi banao.
2. **Meta app + Instagram token** (pehle wale `SETUP_GUIDE` ka Step 2): token aur Instagram account ID.
3. **Cloudinary free account**: Cloud name, API key, API secret.

> `api_key.txt`, `.env`, `config.json` ko GitHub par KABHI upload mat karna. Is folder me wo hain hi nahi.

## Step 1: GitHub repo
1. github.com par account banao, **New repository** banao.
2. **Public** chuno (recommended). Kaaran: public repo me GitHub Actions free aur unlimited hai.
   Private repo me sirf 2,000 minute/month milte hain, jo har 15 minute ke tick ke liye kam padte hain.
   (Private rakhna ho to `.github/workflows/reels.yml` me `*/15` ko `*/30` karo, par timing aur dheeli ho jayegi.)
3. Is folder ki saari files repo me upload karo (**Add file > Upload files**, folder drag karke).
   `.github` folder bhi jana chahiye. Na jaye to **Add file > Create new file** me naam
   `.github/workflows/reels.yml` likhkar uski content paste karo.

Public repo me kya dikhega: tumhare quotes, captions aur `Topics.txt`. Keys nahi dikhengi (wo Secrets me rehti hain),
aur Instagram token DB me encrypted rehta hai.

## Step 2: Secrets
Repo > **Settings > Secrets and variables > Actions > New repository secret**. Ye banao:

| Secret | Kya hai |
|---|---|
| `IG_ACCESS_TOKEN` | Instagram token |
| `IG_USER_ID` | Instagram account ID (optional) |
| `CLOUDINARY_CLOUD_NAME` | Cloudinary cloud name |
| `CLOUDINARY_API_KEY` | Cloudinary API key |
| `CLOUDINARY_API_SECRET` | Cloudinary API secret |
| `GEMINI_API_KEY` | nayi Gemini key |
| `TELEGRAM_BOT_TOKEN` | optional (neeche) |
| `TELEGRAM_CHAT_ID` | optional (neeche) |

Optional **Variables** (same page, "Variables" tab): `TIMEZONE` (default Asia/Kolkata),
`REEL_SLOTS` (jaise `09:00,13:00,18:00,21:00`), `JITTER_MINUTES` (default 7).

## Step 3: Telegram alerts (free, optional par recommended)
1. Telegram me **@BotFather** kholo, `/newbot` bhejo, naam do. Wo ek token dega -> `TELEGRAM_BOT_TOKEN`.
2. Apne naye bot ko ek message bhejo ("hi").
3. Browser me kholo: `https://api.telegram.org/bot<TOKEN>/getUpdates` ( `<TOKEN>` ki jagah apna token).
   Usme `"chat":{"id": 123456789` dikhega -> wo `TELEGRAM_CHAT_ID`.

Alert tab aata hai jab: reel fail ho, token refresh ho ya fail ho, quotes na bane, aur roz raat 11 baje summary.

## Step 4: Topics
`Topics.txt` me **ek line = ek topic**. Jitne zyada topics, utne alag quotes. Har batch agla topic uthata hai.
Abhi sirf ek line hai, 8-10 topics daal do (jaise self-respect, discipline, breakup, hustle, silence...).

## Step 5: Pehli baar chalao
Repo > **Actions** tab > **reels-autopilot** > **Run workflow**. Log me dikhega ki quotes bane aur schedule hua.
Uske baad ye khud har 15 minute me chalta rehta hai. Sab kuch karne ke baad roz kuch nahi karna.

Pehle apne PC par test karna ho: `.env.example` ko `.env` banao, bharo, phir
`pip install -r requirements.txt`, `python main.py check` (token + Instagram test),
aur `python main.py tick --dry-run --quotes quotes.json` (bina post kiye test).
`status` command se pending/done reels dekh sakte ho.

## Jaanne wali baatein
- **Timing:** GitHub ka timer kabhi 5-15 minute late ho sakta hai, isliye reel apne slot se thodi late post ho sakti hai.
  Plus har slot par +/-7 minute ka random jitter hai, taaki roz exact ek hi minute par post na ho.
- **Token:** Har 30 din me khud refresh hota hai. Alert aaye ki fail hua, to Meta se naya token generate karke
  `IG_ACCESS_TOKEN` secret update kar do. Naya token apne aap apna liya jata hai.
- **Public repo:** 60 din koi activity na ho to GitHub schedule band kar deta hai. Yahan har tick ke baad state commit hoti hai, isliye ye nahi hoga.
- **Dono ek saath nahi:** GitHub aur `python main.py loop` (PC) ko ek saath mat chalao. Dono ka alag schedule ho jayega aur duplicate post ho sakti hain.
- **Rok‌na ho:** Actions tab > reels-autopilot > "..." > **Disable workflow**.
- **Reach:** 12 ek jaisi quote reels roz Instagram par reach gira sakti hain. Dekhte raho, zarurat ho to `REEL_SLOTS` se kam karo.
