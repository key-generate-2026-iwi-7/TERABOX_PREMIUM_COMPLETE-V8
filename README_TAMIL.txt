TERABOX PREMIUM NEON - COMPLETE PROJECT
=======================================

இந்த ZIP-ல் Bot + Telegram Mini App HTML Player + API Integration + Admin Panel
அனைத்தும் ஒரே Project-ல் உள்ளன. Web App HTML/CSS/JavaScript, bot.py-யில் server
route ஆக உள்ளடக்கப்பட்டுள்ளது; தனியாக HTML கோப்பாக இல்லை.

முக்கிய கோப்புகள்:
- bot.py             : Telegram Bot, Admin Panel, API, Mini App Player, stream routes
- requirements.txt   : Python dependencies
- .env.example       : தேவையான Environment Variables மாதிரி
- .gitignore         : ரகசிய .env மற்றும் runtime data-ஐ Git-ல் சேர்க்காமல் பாதுகாக்கும்
- Procfile           : Hosting start command
- render.yaml        : Render deployment மற்றும் persistent disk மாதிரி அமைப்பு

LOCAL SETUP:
1. .env.example-ஐ .env என்று நகலெடுக்கவும்.
2. BOT_TOKEN மற்றும் OWNER_ID நிரப்பவும்.
3. pip install -r requirements.txt
4. python bot.py

RENDER SETUP:
1. Project-ஐ GitHub repository-க்கு upload செய்யவும்.
2. Render-ல் Web Service உருவாக்கி repository-ஐ இணைக்கவும்.
3. Environment Variables:
   BOT_TOKEN=உங்கள் Telegram Bot Token
   OWNER_ID=உங்கள் Telegram numeric user ID
   DATA_DIR=/var/data
   WEBAPP_LOGO_URL=உங்கள் நேரடி HTTPS logo image URL (விருப்பம்)
4. Persistent Disk mount path /var/data அமைக்கவும்.
5. Deploy செய்யவும்.
6. Bot Admin Panel-ல் TeraBox API Key சேர்த்து Test API இயக்கவும்.

API KEY:
- TERABOX_API_TOKEN-ஐ ஆரம்பத்தில் .env / Render Environment-ல் அமைக்கலாம்.
- அல்லது Bot Admin Panel -> TeraBox API Key வழியாக சேர்க்கலாம்/மாற்றலாம்.
- Admin Panel-ல் சேமித்த key SQLite settings database-ல் வைக்கப்படும்.
- API Key-ஐ GitHub repository, HTML, அல்லது இங்கே ChatGPT-ல் பகிர வேண்டாம்.

MINI APP FLOW:
- User TeraBox public share link அனுப்புகிறார்.
- Bot API-யை பயன்படுத்தி file metadata மற்றும் download/stream URL பெற முயற்சிக்கும்.
- Video/Audio file-க்கு Download மற்றும் Watch buttons வரும்.
- Download Telegram file delivery-ஐ பயன்படுத்தும்.
- Watch மட்டும் Telegram Mini App player-ஐ திறக்கும்.
- Telegram initData server-side-ல் verify செய்யப்படுகிறது.
- First visit-ல் animated space-ring splash; பின்னர் விரைவான entry.

LOGO:
Render Environment-ல் WEBAPP_LOGO_URL-க்கு நேரடி HTTPS JPG/PNG/WebP URL கொடுக்கவும்.
பட URL-ஐ server/browser அணுகக்கூடியதாக இருக்க வேண்டும். Image host hotlink/CORS
கட்டுப்பாடுகள் இருந்தால் படம் காட்டப்படாமல் போகலாம்.

IMPORTANT LIMITS:
- TeraBox API provider-ன் free credits, API response format, account limits மாறலாம்.
- Video streaming browser support, provider stream URL validity, HTTP Range support,
  Render bandwidth/storage ஆகியவற்றைப் பொறுத்தது.
- Telegram file upload அளவு Telegram விதிகளுக்கும் Bot API mode-க்கும் உட்பட்டது.
- Render free service தூங்கலாம்; persistent disk/uptime plan-ஐப் பொறுத்தது.
- Public share links மற்றும் பதிவிறக்க அனுமதி உள்ள கோப்புகளையே பயன்படுத்தவும்.
- .env-ஐ GitHub-க்கு commit செய்ய வேண்டாம்.

இந்த ZIP live production-ல் API key, Telegram bot token, மற்றும் உண்மையான TeraBox
share link இல்லாமல் முழுமையாக end-to-end சோதிக்கப்படவில்லை.

v2 புதிய மாற்றங்கள்:
- பல-இணைப்பு (16) வேக டவுன்லோட் (DL_CONNECTIONS), உண்மையான வேகம்/ETA காட்சி
- புதிய Welcome message + banner.jpg படம்
- Clone bot: Welcome-க்கு கீழே 🤖 Clone Bots பட்டன் (main bot-க்கு திறக்கும்), keyboard-ல் Clone பட்டன் இல்லை
- Emoji மெசேஜ் அழிந்தாலும் keyboard போகாது (keyboard தனி நிரந்தர மெசேஜில்)
- .env.example: BOT_TOKEN, OWNER_ID, DATA_DIR, PORT, MAX_PARALLEL, CLONE_LIMIT, DL_CONNECTIONS, TERABOX_API_TOKEN, WEBAPP_LOGO_URL
- பெரிய கோப்பு (TG_UPLOAD_LIMIT_MB=50 மேல்): டவுன்லோட்/அப்லோட் இல்லாமல் நேரடியாக ⬇️ Download + ▶️ Watch பட்டன்கள்
- Watch (Mini App) பிளேயரில் Quality தேர்வு (provider கொடுக்கும் quality-கள்)
- டவுன்லோட் தானாக 8 → 3 → 1 இணைப்பு என்று குறைத்து முயலும்
