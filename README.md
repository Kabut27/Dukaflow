# 🚀 DukaFlow (DukaBot) — Automated Digital Store Telegram Bot & Mini App

**DukaFlow** ni bot ya Telegram + Web/Mini App ya kuuza bidhaa za kidijitali (`eSIM`, `VPN / 3x-ui`, `CODE`, `FILE`, `MANUAL`, na Multi-Vendor Marketplace) ndani ya **Docker**.

---

## ✨ Uwezo Mkuu
- **Bidhaa:** `eSIM` (QR + LPA), `VPN / 3x-ui`, `CODE` (vocha/akaunti), `FILE`, `MANUAL` (Delivery na muuzaji/vendor).
- **Malipo:** **Selcom Lipa Namba** (SMS verification + USSD steps: M-Pesa, Mixx by Yas, Airtel Money, HaloPesa), **Mobile Money AutoPay (Dalipay)**, **Binance Pay**, **USDT (BEP20)**, **Wallet**, na **Redeem Codes**.
- **Mini App & Web Store:** Inafanya kazi ndani ya Telegram (`/app`) na kwenye browser (Chrome) ikiwa na Dark/Light mode, EN/SW, Live Support chat, na Admin/Vendor panels.
- **Usalama:** Container `read_only: true`, non-root user (`10001`), AES-256-GCM encrypted backups, 2FA TOTP kwa Owner, na [deploy_safe.sh](./deploy_safe.sh) yenye pytest + healthcheck + auto-rollback.
- **Muda wa kulipia oda:** Selcom/Dalipay = **dk 20** (`SELCOM_ORDER_EXPIRE_MINUTES=20`), Binance Pay/BEP20 = **dk 15** (`ORDER_EXPIRE_MINUTES=15`).

---

## 🆕 1. Kuweka Kwenye VPS Mpya (Kutoka GitHub — Fresh Install)

Kwenye VPS mpya (Ubuntu/Debian, kama `root`):

### A. Kama repo ni **Private**, tengeneza deploy key ya SSH
```bash
apt-get update -y && apt-get install -y git curl
ssh-keygen -t ed25519 -C "dukabot-vps-mpya" -f ~/.ssh/dukabot_deploy -N ""
cat ~/.ssh/dukabot_deploy.pub
```
Weka public key hiyo kwenye: **GitHub → `Kabut27/Dukaflow` → Settings → Deploy keys → Add deploy key** *(tiki Allow write access kama unataka auto-sync)*.

### B. Clone na deploy kwa amri moja
```bash
GIT_SSH_COMMAND="ssh -i ~/.ssh/dukabot_deploy -o IdentitiesOnly=yes" \
  git clone git@github.com:Kabut27/Dukaflow.git /root/dukabot
cd /root/dukabot
git config core.sshCommand "ssh -i /root/.ssh/dukabot_deploy -o IdentitiesOnly=yes"
sudo bash deploy.sh
```
**Kitakachotokea:**
1. Kama `.env` haipo, `deploy.sh` itafungua `install.sh` na kusakinisha **Docker + Compose** kiotomatiki.
2. Chagua **`1` (New Install)**.
3. Ingiza `BOT_TOKEN`, `ADMIN_IDS`, na `BACKUP_PASSPHRASE` *(au bonyeza Enter itengeneze nenosiri imara — lihifadhi!)*.
4. Bot itawaka ndani ya Docker. Fungua Telegram, tuma **`/admin` → System & Backup → Store & Payment Setup** kuweka malipo, domain (`g.rayoo.uk`), na Mini App.

*(Kama unahitaji Caddy HTTPS ya `/app` na `/api/shop`, endesha `bash caddy.sh`.)*

---

## ♻️ 2. Kuhamia VPS Mpya Bila Kupoteza Wateja (Migration / Restore)

### Njia A — Kutumia **Full Backup** (Inayopendekezwa)
1. **Kwenye VPS ya zamani:** tengeneza full backup (au pakua backup ya kila siku kutoka Telegram):
   ```bash
   cd /root/dukabot && bash deploy.sh --backup
   ```
   Chagua **`2` (Full Migration Bundle)** — inatengeneza `/root/dukabot_full_*.tar.gz` (DB + `.env` + `.redeem_secret` zimesimbwa AES-256-GCM).
2. **Tuma kwenda VPS mpya:**
   - Kutoka VPS ya zamani: `scp /root/dukabot_full_*.tar.gz root@IP_YA_VPS_MPYA:/root/`
   - Au kutoka simu (Termux): `scp ~/storage/downloads/Telegram/dukabot_full_*.tar.gz root@IP_YA_VPS_MPYA:/root/`
3. **Kwenye VPS mpya:**
   ```bash
   mkdir -p /root/dukabot && tar -xzf /root/dukabot_full_*.tar.gz -C /root/dukabot
   cd /root/dukabot && sudo bash deploy.sh --fresh
   ```
   Chagua **`2` (Restore Backup)**, bonyeza **Enter** (mafaili tayari yapo `~/dukabot`), weka `BACKUP_PASSPHRASE` yako.
4. **Simamisha bot kwenye VPS ya zamani** ili zisigongane (`409 Conflict`):
   ```bash
   cd /root/dukabot && docker compose down
   ```

### Njia B — Clone GitHub + Hamisha `.env` na `data/`
```bash
# Kwenye VPS ya zamani (simamisha kwanza ili SQLite DB iwe safi):
cd /root/dukabot && docker compose down
scp -r /root/dukabot/.env /root/dukabot/data root@IP_YA_VPS_MPYA:/root/dukabot/

# Kwenye VPS mpya (baada ya git clone /root/dukabot):
cd /root/dukabot && sudo bash deploy.sh
```
> **Muhimu:** Hakikisha `data/.redeem_secret` (au `REDEEM_SECRET` kwenye `.env`) imehamishwa pamoja na `data/esim_bot.db` ili siri zilizosimbwa zifunguke.

---

## 🔄 3. Ku-update & Amri za Kila Siku
```bash
cd /root/dukabot
sudo bash deploy.sh              # Vuta GitHub + AST check + build + 248 tests + deploy + healthcheck
sudo bash deploy.sh --no-pull    # Deploy code iliyopo VPS bila kuvuta GitHub
sudo bash deploy.sh --backup     # Tengeneza backup mpya
docker compose ps                # Hali ya container
docker compose logs -f --tail=50 # Logs za moja kwa moja
docker compose restart           # Restart bot
```

### Logs za Two-Way GitHub Auto-Sync (kama umeweka timer)
```bash
journalctl -u dukabot-git-sync.service -n 30 --no-pager
systemctl status dukabot-git-sync.timer
```

---

## 🗑️ 4. Ku-uninstall DukaBot Pekee (Salama Kwa Bot Zingine)
> **Onyo:** Hii itafuta DukaBot, database, na mipangilio yake (haigusi Docker wala bot nyingine).
```bash
systemctl disable --now dukabot-git-sync.timer 2>/dev/null || true
cd /root/dukabot && docker compose down --rmi local --volumes --remove-orphans
rm -rf /root/dukabot
```
