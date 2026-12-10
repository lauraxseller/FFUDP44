# FINALGLORYWEB

Full Guild Glory / XNF LIVE panel: website, admin panel, Telegram bot, guest
engine, pre-generated guest pool, FamGateway UPI payments and 45-minute squads.

**Read `README_VPS_HINDI.md` for the complete deployment guide.**

## Requirements

- Ubuntu 22.04 / 24.04 VPS
- **Python 3.13.x** (required: `web_server.pyc` is compiled for 3.13)
- Node.js 20+ (22 LTS recommended)
- 2 vCPU / 4 GB RAM minimum; 4 vCPU / 8 GB for full load

## Fast install

```bash
cd /opt/FINALGLORYWEB
sudo bash deploy/install.sh
sudo nano /opt/finalglory/web.env    # set PUBLIC_SITE_URL
sudo systemctl restart finalglory
```

Then set up Nginx + HTTPS:

```bash
sudo cp /opt/finalglory/deploy/nginx-finalglory.conf /etc/nginx/sites-available/finalglory
sudo nano /etc/nginx/sites-available/finalglory   # server_name
sudo ln -sf /etc/nginx/sites-available/finalglory /etc/nginx/sites-enabled/finalglory
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d panel.yourdomain.com
```

## Run manually (debug)

```bash
cd /opt/finalglory
.venv/bin/python run_web_local.py
```

Panel: `http://127.0.0.1:8000` (put Nginx in front for public access).

## Important files

- `web.env` — bot token, payment keys, public URL, limits (keep private)
- `data/keygate.db` — users, wallet, orders, tickets
- `data/guest_secret.key` — guest password encryption key
- `web_logs/` — pregen log + runtime files (panel/bot logs go to journald)
- `deploy/` — install script, systemd unit, nginx config, backup script

## Notes

- Do not expose ports 8000/3100 publicly; use Nginx on 80/443.
- Add `@XNFKEYBOT` as admin to all four channels/groups, otherwise the
  free-credit join check cannot work.
- Keep `web.env`, `data/` and backups private (they contain credentials).
- The included `web_server.pyc` cannot be edited; runtime fixes live in
  `run_web.py`, `keygate.py`, `panel_ext.py` and `engine_craft/craft_api.py`.
