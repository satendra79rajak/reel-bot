# Best Performers & Growth Audit — @lensbysatendra

## 2026-12-27 Deep Audit (152 Published Reels | Dec 1 – Dec 27, 2026)

- **Followers:** `143` (Dec 10) -> `144` (Dec 27) — **+1 net follower** across 80+ reels (profile conversion bottleneck + low share rate).
- **Pre-Dec 15 Original Mix (`n=102`):** Median best views `153.5` (mean `161.2`, max `495`), `12` shares, `30` saves, median watch time `2.86s`.
- **Post-Dec 15 Competitor Scout v1 (`n=50`):** Median best views `124.0` (mean `122.1`, max `171`), ONLY `3` shares (`0.06/reel`), `11` saves, `0` organic non-bot comments, median watch time `2.70s` (`39.5%` completion).

### Duration Proof (Direct From Own Account DB)
- `<= 7.5s` Reels (`n=125`): **146.0 median / 156.1 mean views** (2.90s avg watch)
- `7.5s – 10.5s` Reels (`n=14`): **123.0 median / 115.8 mean views** (2.58s avg watch)
- `> 10.5s` Reels (`n=13`): **116.0 median / 109.1 mean views** (2.82s avg watch — <20% completion killed reach!)

### Top Performers (What Actually Worked)
- `#101` — *"Asli sukoon un logon mein hai..."* — **495 max views**, viral score `833`, mood `dark`.
- `#130` — *"Yeh jang tab tak chalti rahegi / Jab tak tumhe yeh maloom na hojaye"* — viral score `517`, mood `motivation`.
- `#109` — *"🗿 Log tumhe pagal kahenge, / jab tak tumhara vision sach na ho."* — viral score `421`, mood `dark`, slot `09:00/21:00`.
- **Format Insights:** `carousel5` (median `177`, mean `158`), `question` (mean `146`), `split` (max `317`, mean `139.1`) outperformed monotone plain `standard` (`122.1` avg post-Dec 15).

### Root Causes Fixed in `reel-bot` (Dec 27, 2026)
1. **Amputated Punchlines:** `wrap_line()` silently sliced `[:2]`, cutting off ending words on live Reels `#169/#170/#171/#174` — fixed to preserve all wrapped words & fit inside grid crops.
2. **Missing Custom Cover:** `post_reel()` never uploaded `cover_url` and used `thumb_offset=2500ms` (often mid-buildup) — fixed to upload centered `cover.jpg`.
3. **Static Freeze & Late Beat Drop:** `zoompan` froze after `0.5s` and `bgm.mp3` waited `3.2s` before showing line 2 (after viewers left at `2.7s`) — upgraded to continuous camera push-in, `1.1s–1.85s` beat drop, and `5.5s–8.5s` tight duration cap with peak BGM slicing.
4. **Tier-3 Ranking Inversion & Off-Niche Scrapes:** Fixed `score_and_rank_reels()` to sort Tier 1 viral outliers first, filtered profanity & non-quote junk (`Peak from marvel`), and added `split` format diversity.
5. **Story-Share Never Fired (`0/152`):** Lowered dynamic early-boost threshold from hardcoded `1500` views to `1.25x` account average (`>=150` floor).
6. **Optimal Slots:** Shifted weak `09:00`/`14:00` slots to `10:30`, `13:30`, `19:00`, `21:30` IST (`11:00`, `14:30`, `19:30`, `22:00` weekends).
