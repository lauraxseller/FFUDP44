# FINALGLORYWEB — VPS Hosting Guide (Roman Hindi)

Ye package poora chalu panel hai: website + admin + Telegram bot + guest engine +
pre-generated pool + FamGateway payment + 45-minute squads.

> **Zaroori:** `web_server.pyc` **Python 3.13** ke liye compile hua hai.
> VPS par Python **3.13.x** hona chahiye. Ubuntu 24.04 ka default 3.12 hai,
> isliye neeche 3.13 install karna zaroori hai. 3.12 par panel
> `bad magic number` error dega.

---

## 1. VPS kaisa lena hai

| Use | CPU | RAM | Disk |
|---|---|---|---|
| Test / 1–2 squads | 2 vCPU | 4 GB | 40 GB |
| Full load (recommended) | 4 vCPU | 8 GB | 60 GB |

- OS: **Ubuntu 24.04 LTS** (fresh install)
- Location: India (Mumbai) ya Singapore — IND accounts ke liye paas
- Provider: Hostinger VPS, Vultr, DigitalOcean, Contabo, Hetzner (koi bhi)
- Open ports: **22 (SSH), 80, 443**
- Domain (recommended): ek subdomain jaise `panel.yourdomain.com`

> 40 squads ek saath chalane ke liye 8 GB RAM aur achha network chahiye.
> Pehle test ke liye 4 GB se shuru kar sakte ho.

---

## 2. ZIP upload karo

Apne PC se:

```bash
scp FINALGLORYWEB.zip root@YOUR_VPS_IP:/opt/
ssh root@YOUR_VPS_IP
cd /opt
unzip FINALGLORYWEB.zip
cd FINALGLORYWEB
```

Folder ka naam `FINALGLORYWEB` hai. Iske andar hi `run_web.py`, `web.env`,
`engine_craft/`, `webapp/`, `deploy/` sab hai.

---

## 3. One-shot install (sabse aasan)

```bash
cd /opt/FINALGLORYWEB
sudo bash deploy/install.sh
```

Ye script khud ye sab karti hai:

1. system packages (nginx, sqlite3, certbot, ufw…)
2. Node.js 22
3. Python 3.13 (deadsnakes PPA)
4. `finalglory` user + `/opt/finalglory` folder
5. Python venv + saari requirements
6. systemd service `finalglory`
7. panel start + health check

Agar sab theek raha to output me:

```json
{"ok":true,"brand":"XNF LIVE", ...}
```

Aur service chal rahi hogi.

### Install ke baad sabse pehla kaam

```bash
sudo nano /opt/finalglory/web.env
```

Ye line apne domain par set karo:

```env
PUBLIC_SITE_URL=https://panel.yourdomain.com
```

Phir:

```bash
sudo systemctl restart finalglory
```

> Domain abhi nahi hai to bhi panel chalega, lekin bot ke links aur payment
> webhook ke liye baad me ye line set karna zaroori hai.

---

## 4. Manual install (agar script use nahi karni)

<details>
<summary>Click karke manual commands dekho</summary>

```bash
# 1) system packages
sudo apt update && sudo apt upgrade -y
sudo apt install -y curl unzip rsync sqlite3 nginx certbot python3-certbot-nginx ufw

# 2) Node.js 20+
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo bash -
sudo apt install -y nodejs
node -v

# 3) Python 3.13
sudo apt install -y software-properties-common
sudo add-apt-repository -y ppa:deadsnakes/ppa
sudo apt update
sudo apt install -y python3.13 python3.13-venv python3.13-dev
python3.13 -V

# 4) app user + folder
sudo useradd -m -s /bin/bash finalglory
sudo mkdir -p /opt/finalglory
sudo rsync -a /opt/FINALGLORYWEB/ /opt/finalglory/
sudo chown -R finalglory:finalglory /opt/finalglory
sudo chmod 600 /opt/finalglory/web.env
sudo chmod 600 /opt/finalglory/data/guest_secret.key /opt/finalglory/data/keygate.db

# 5) venv + requirements
sudo -u finalglory python3.13 -m venv /opt/finalglory/.venv
sudo -u finalglory /opt/finalglory/.venv/bin/pip install -U pip wheel
sudo -u finalglory /opt/finalglory/.venv/bin/pip install -r /opt/finalglory/requirements.txt

# 6) service
sudo cp /opt/finalglory/deploy/finalglory.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now finalglory
sudo systemctl status finalglory --no-pager
```

</details>

### Agar `python3.13` install na ho (deadsnakes fail)

`uv` se Python 3.13 install karo (koi PPA nahi chahiye):

```bash
sudo -u finalglory bash -lc 'curl -LsSf https://astral.sh/uv/install.sh | sh'
sudo -u finalglory /home/finalglory/.local/bin/uv python install 3.13
sudo -u finalglory /home/finalglory/.local/bin/uv venv --python 3.13 /opt/finalglory/.venv
sudo -u finalglory /home/finalglory/.local/bin/uv pip install \
  --python /opt/finalglory/.venv/bin/python -r /opt/finalglory/requirements.txt

sudo systemctl restart finalglory
```

Check:

```bash
/opt/finalglory/.venv/bin/python -V     # Python 3.13.x hona chahiye
```

---

## 5. Nginx + HTTPS domain

```bash
sudo cp /opt/finalglory/deploy/nginx-finalglory.conf /etc/nginx/sites-available/finalglory
sudo nano /etc/nginx/sites-available/finalglory
# server_name panel.yourdomain.com;  <-- apna domain

sudo ln -sf /etc/nginx/sites-available/finalglory /etc/nginx/sites-enabled/finalglory
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t
sudo systemctl reload nginx
```

Domain ka DNS **A record** VPS IP par point karo, phir:

```bash
sudo certbot --nginx -d panel.yourdomain.com
```

Certbot khud HTTPS laga dega aur HTTP → HTTPS redirect bhi.

Browser me kholo:

```
https://panel.yourdomain.com
```

### Domain nahi hai? Temporary Quick Tunnel

Production ke liye domain hi use karo. Sirf testing ke liye:

```bash
sudo bash /opt/finalglory/deploy/cloudflared-quick.sh
```

Jo `https://xxxx.trycloudflare.com` URL aaye, usse `web.env` me daalo:

```bash
sudo nano /opt/finalglory/web.env
# PUBLIC_SITE_URL=https://xxxx.trycloudflare.com
sudo systemctl restart finalglory
```

> Quick Tunnel ka URL har restart par badal jata hai. URL badle to
> `PUBLIC_SITE_URL` dobara update karo, warna bot links aur payment webhook
> galat jagah jayenge. Isliye permanent solution domain + Nginx hai.

---

## 6. Firewall

```bash
sudo ufw allow OpenSSH
sudo ufw allow 'Nginx Full'
sudo ufw enable
sudo ufw status
```

Port **8000** aur **3100** bahar se open mat karo. Nginx hi public entry hai.

---

## 7. Telegram bot setup

Bot token pehle se `web.env` me hai (`@XNFKEYBOT`).

### 7.1 Bot ko channels me admin banao (bahut zaroori)

Bot `getChatMember` se check karta hai ki user join hai ya nahi. Iske liye bot
khud in sab me **admin** hona chahiye:

1. **XNF UPDATES** — `@XNF_UPDATES`
2. **XNF LIVE** — `@XNFLIVE`
3. **XNF AUTOLIKE GROUP** — `@XNFLIKES`
4. **MIDxOFFICIAL** — `@JOINONLYFORTRUSTED`

Har channel/group → Administrators → Add Admin → `@XNFKEYBOT`.

### 7.2 BotFather

- `/setprivacy` → Disable (group me commands ke liye)
- `/setcommands` optional
- Bot username `@XNFKEYBOT` hi rehne do

### 7.3 Admin IDs

`web.env` me pehle se 8 admin IDs hain:

```env
TELEGRAM_ADMIN_IDS=7136653276,8856887036,...
TELEGRAM_ADMIN_CHAT_ID=7136653276
```

In IDs par missed/bypass block nahi lagega aur ticket notifications jayengi.

### 7.4 Free Credit flow

1. User website par header me **🎁 Free Credit** dabata hai
2. Bot link khulta hai → `/start`
3. Bot pehle join check karta hai
4. Join nahi hai to **blue channel buttons + red VERIFY NOW** aata hai
5. Join karke VERIFY dabane par **1 FREE CREDIT** wallet me
6. Ek Telegram ID se sirf **ek baar**

> **Bahut zaroori:** Bot ek hi jagah chalna chahiye. VPS start karne se pehle
> apne PC ka panel/bot band kar do (ya PC shutdown). Agar same token do jagah
> poll karega to Telegram `Conflict: terminated by other getUpdates` dega aur
> bot kabhi reply karega kabhi nahi. Local `tg_bot.py` / `run_web_local.py`
> band karo, phir VPS service restart karo.

---

## 8. FamGateway payment (QR + webhook)

`web.env` me key pehle se hai. Bas ye pakka karo:

```env
PUBLIC_SITE_URL=https://panel.yourdomain.com
FAM_API_KEY=fam_...
FAM_API_BASE=https://famgateway.in
```

- Buy Credits → QR par **10 minute ka timer**
- Dialog band karke wapas aao → **wahi QR / wahi order** resume hota hai
- 10 minute baad → QR expire, naya payment generate karna padta hai
- Payment aate hi **webhook auto-settle** karta hai (credits turant add)
- Webhook ke liye domain public HTTPS hona chahiye

Test:

1. Panel me login karo
2. Buy Credits → 1 credit → UPI QR
3. Asli ₹35 payment karo
4. 10–30 second me wallet me credit aa jana chahiye
5. Na aaye to **Check payment** dabao (polling fallback)

Logs:

```bash
journalctl -u finalglory -f | grep -i -E 'fam|webhook|order'
```

---

## 9. Admin panel / login

- URL: `https://panel.yourdomain.com`
- Root `/` par **homepage (first page)** khulta hai — wahan se Sign in / Create account latest UI me jata hai
- Admin login: `XNFGLORY77` / `XNF@!!`
- Dashboard → **Tickets & Settings** (in-app khulta hai)
- Admin Panel tab: Members, Redeem, Announcements, Activity, Guest IDs
- Tickets: Open = Yellow, Closed = Red, Resolved = Green
- Ticket numbers user ke liye `#1`, `#2`… (user-relative)
- Payment order display: `GLORY-1234` style

**Pehle din hi admin password change karo** (Profile / Account settings se).
Public panel par purana password kabhi mat chhodo.

---

## 10. Guest pool / pregen

Panel **10 working guest IDs** pehle se ready rakhta hai (tez launch). Pregen
worker har ID ko save karne se **pehle login check** karta hai; banned/dead ID
pool me nahi jaati.

### Launch par accounts kaise chunte hain

Har squad launch par ye priority hoti hai:

1. **Admin JSON file IDs** — Admin Panel → Guest IDs → JSON upload
   (`engine_xnf/guest_pool.json`). Agar file me 4 ya usse zyada **valid** IDs
   hain to launch seedha inhi ko use karta hai (sabse pehle).
2. **Pregen backup pool** — har ID launch par dobara login-check hoti hai;
   banned ID skip ho jaati hai.
3. **Saved working accounts** — recent working IDs (newest first).
4. **Fresh generation** — sirf tab jab upar ke sab short hon. Sirf working
   IDs save hoti hain.

Agar 4 ID hain lekin 1 bhi banned hai to baaki 3 + backup se 4 poore kiye
jayenge. 4 se kam working mile to bhi minimum 2 par launch chalta hai.

Admin JSON upload format:

```json
[{"uid":"1234567890","password":"pass","region":"IND"}]
```

Ya har line `UID:PASSWORD` (region default IND). Upload turant apply hota hai.

- Guest account ek hi baar use hota hai
- Saved accounts launch ke baad `engine_xnf/accounts.json` me update rehte hain
- Pregen pool khatam → worker khud 10 tak refill karta rehta hai

Pregen logs:

```bash
tail -f /opt/finalglory/web_logs/pregen.out.log
```

> VPS ka IP Garena se block ho sakta hai. Permanent solution: residential
> proxies ya verified pool IDs. Tab tak admin upload + pregen pool use karo.

---

## 11. Squad launch

- Session: **45 minute** (`SQUAD_MAX_HOURS=0.75`)
- Accounts: admin JSON → pregen → saved → fresh (banned IDs auto-skip)
- Launch par live progress: accounts 0/4 → 4/4 → bio → guild join → match
- Stop / Restart / Delete — teeno one-click
- Delete karte hi bots band, dobara auto-resume nahi
- Max 40 squads ek saath (`MAX_ACTIVE_JOBS=40`)
- Glory: clan total + weekly live; group detail = us group ke bots ka sum
- Per-bot glory captain ke accept ke baad update hoti hai (Garena rule)

---

## 12. Service commands

```bash
# status
sudo systemctl status finalglory --no-pager

# restart
sudo systemctl restart finalglory

# stop / start
sudo systemctl stop finalglory
sudo systemctl start finalglory

# live logs (panel + bot dono yahin)
journalctl -u finalglory -f

# sirf bot
journalctl -u finalglory -f | grep -i -E 'bot|telegram|free'

# pregen pool log
tail -f /opt/finalglory/web_logs/pregen.out.log
```

Health:

```bash
curl -s http://127.0.0.1:8000/health
bash /opt/finalglory/deploy/health.sh
```

---

## 13. Backup

```bash
sudo bash /opt/finalglory/deploy/backup.sh
```

Backup `/opt/finalglory-backups/` me jata hai:

- `keygate.db` ka consistent snapshot
- `web.env`
- guest secret
- engine accounts / token cache / pregen pool

Restore:

```bash
sudo systemctl stop finalglory
sudo cp /opt/finalglory-backups/keygate-XXXX.db /opt/finalglory/data/keygate.db
sudo chown finalglory:finalglory /opt/finalglory/data/keygate.db
sudo systemctl start finalglory
```

Cron (roz 3 baje):

```bash
sudo crontab -e
# ye line add karo:
0 3 * * * /bin/bash /opt/finalglory/deploy/backup.sh >> /var/log/finalglory-backup.log 2>&1
```

---

## 14. Update kaise kare

Naya ZIP aaye to:

```bash
sudo systemctl stop finalglory
# purana data safe rakho
sudo cp -a /opt/finalglory/web.env /opt/finalglory/web.env.bak
sudo cp -a /opt/finalglory/data /opt/finalglory/data.bak

cd /opt
unzip -o FINALGLORYWEB-new.zip
sudo rsync -a --exclude web.env --exclude data --exclude web_logs --exclude web_jobs \
  /opt/FINALGLORYWEB/ /opt/finalglory/
sudo chown -R finalglory:finalglory /opt/finalglory
sudo -u finalglory /opt/finalglory/.venv/bin/pip install -r /opt/finalglory/requirements.txt
sudo systemctl start finalglory
```

> `web.env` aur `data/` kabhi overwrite mat karo — usme users, wallet,
> orders aur guest secret hai.

---

## 15. Troubleshooting

| Problem | Reason | Fix |
|---|---|---|
| `bad magic number` / `ImportError` | Python 3.12 | `python3.13 -V` check karo; venv 3.13 se banao |
| `python3.13` package nahi mil raha | PPA issue | `uv` fallback use karo (section 4 ke neeche) |
| `[webapp] Node.js not found` | Node missing | `node -v`; NodeSource 22 install |
| 502 Bad Gateway | service down | `journalctl -u finalglory -n 100` |
| Panel blank / React error | Node build / stale cache | `systemctl restart finalglory`; hard refresh |
| Bot reply nahi de raha | token conflict / network | purana bot band; `getUpdates` conflict check |
| Join check fail | bot channel admin nahi | 4 channels me `@XNFKEYBOT` admin |
| Webhook settle nahi | domain/HTTPS galat | `PUBLIC_SITE_URL` fix + restart; `Check payment` |
| Guest generate fail / 429 | IP rate limit | pregen pool / admin JSON upload / proxies |
| Upload 413 | Nginx limit | config me `client_max_body_size 50m` (already hai) |
| Permission denied | file owner root | `chown -R finalglory:finalglory /opt/finalglory` |
| Port 8000 busy | purana process | `ss -ltnp \| grep 8000`; service restart |
| Cloudflare URL badal gaya | Quick Tunnel | `PUBLIC_SITE_URL` update + restart; production me domain |

Useful debug:

```bash
ss -ltnp | grep -E ':8000|:3100'
pgrep -af 'run_web|tg_bot|pregen|index.mjs'
journalctl -u finalglory -n 200 --no-pager
```

---

## 16. Security checklist

- [ ] `web.env` par `chmod 600`
- [ ] `data/guest_secret.key` aur `keygate.db` par `chmod 600`
- [ ] Admin password change
- [ ] SSH key login + root password login off
- [ ] UFW on, sirf 22/80/443 open
- [ ] Domain HTTPS (certbot)
- [ ] ZIP kisi ke saath share mat karo (token + FAM key + DB hai)
- [ ] `/opt/finalglory-backups` ko bhi private rakho
- [ ] Bot token kabhi browser/JS me mat daalo

---

## 17. File map (kya kahan hai)

```
/opt/finalglory/
├── run_web.py            # FastAPI launcher (port 8000) + hardening
├── run_web_local.py      # web + Telegram bot supervisor (systemd isi ko chalata hai)
├── run_webapp.py         # Node shop UI launcher (port 3100, internal)
├── web_server.pyc        # compiled panel backend (Python 3.13)
├── admin_new.html        # latest-design Admin Panel + Tickets & Settings page
├── keygate.py            # users, wallet, orders, keys, guests
├── panel_ext.py          # tickets, announcements, telegram status
├── tg_bot.py             # @XNFKEYBOT free-credit + join gate
├── worker.py             # squad job runner
├── pregen_worker.py      # keeps 10 guest IDs ready
├── bot_cleanup.py        # zombie squad cleaner
├── banner_api.py         # optional banner/UID helper
├── public_tunnel.py      # optional Cloudflare quick tunnel
├── engine_craft/         # guest gen + bio + guild + match engine (primary)
├── engine_xnf/           # saved-account / pool fallback engine
├── webapp/.output/       # built website (Node server + assets)
├── data/keygate.db       # users, wallet, orders, tickets
├── data/guest_secret.key # guest password encryption key
├── web_logs/             # runtime logs
├── web_jobs/             # job spec files
├── bin/cloudflared       # optional Linux tunnel binary
├── deploy/               # install.sh, systemd, nginx, backup
└── web.env               # config (private)
```

---

## 18. Quick checklist (copy-paste)

```bash
# install
cd /opt/FINALGLORYWEB && sudo bash deploy/install.sh

# configure domain
sudo nano /opt/finalglory/web.env   # PUBLIC_SITE_URL=https://panel.yourdomain.com
sudo systemctl restart finalglory

# nginx + ssl
sudo cp /opt/finalglory/deploy/nginx-finalglory.conf /etc/nginx/sites-available/finalglory
sudo nano /etc/nginx/sites-available/finalglory   # server_name
sudo ln -sf /etc/nginx/sites-available/finalglory /etc/nginx/sites-enabled/finalglory
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d panel.yourdomain.com

# firewall
sudo ufw allow OpenSSH && sudo ufw allow 'Nginx Full' && sudo ufw enable

# verify
curl -s http://127.0.0.1:8000/health
sudo systemctl status finalglory --no-pager
```

Bas. Panel live hoga:

```
https://panel.yourdomain.com
```

Admin: `XNFGLORY77` / `XNF@!!` (turant change karo).
