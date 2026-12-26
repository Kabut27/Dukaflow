# 🚀 DukaFlow (DukaBot) — Digital Store Bot & Mini App

Bot ya Telegram + Web/Mini App ya kuuza bidhaa za kidijitali (`eSIM`, `VPN / 3x-ui`, `CODE`, `FILE`, `MANUAL`, Multi-Vendor) ndani ya **Docker**.

---

## ✨ Uwezo Mkuu
- **Bidhaa:** `eSIM` (QR + LPA), `VPN / 3x-ui`, `CODE`, `FILE`, `MANUAL` (Vendor delivery).
- **Malipo:** **Selcom Lipa Namba** (SMS + USSD: M-Pesa, Mixx by Yas, Airtel Money, HaloPesa), **Dalipay AutoPay**, **Binance Pay**, **USDT (BEP20)**, **Wallet**, **Redeem Codes**.
- **Mini App:** `/app` kwenye Telegram na Chrome (Dark/Light mode, EN/SW, Live Support, Admin/Vendor panel).
- **Usalama:** `read_only: true`, non-root (`10001`), AES-256-GCM encrypted backups, 2FA TOTP, na [deploy_safe.sh](./deploy_safe.sh) (pytest + healthcheck + rollback).
- **Muda wa kulipia oda:** Selcom/Dalipay = **dk 20**, Binance Pay/BEP20 = **dk 15**.

---

## 🆕 1. Kuweka Kwenye VPS Mpya (Repo ni **Private**)

### A. Tengeneza SSH Deploy Key kwenye VPS mpya
```bash
apt-get update -y
apt-get install -y git curl openssh-client
mkdir -p ~/.ssh && chmod 700 ~/.ssh

ssh-keygen -t ed25519 \
  -C "dukabot-vps-mpya" \
  -f ~/.ssh/dukabot_deploy \
  -N ""

cat ~/.ssh/dukabot_deploy.pub
```
Nakili mstari wote (`ssh-ed25519 ...`) kisha weka kwenye GitHub:
1. Fungua: **https://github.com/Kabut27/Dukaflow/settings/keys**
2. Bonyeza **Add deploy key**
3. Title: `dukabot-vps-mpya`
4. Paste key kwenye kisanduku cha **Key**
5. Tiki **Allow write access** *(muhimu kwa auto-sync)*
6. Bonyeza **Add key**

### B. Clone na Deploy
```bash
ssh-keyscan github.com >> ~/.ssh/known_hosts

GIT_SSH_COMMAND="ssh -i ~/.ssh/dukabot_deploy -o IdentitiesOnly=yes" \
  git clone git@github.com:Kabut27/Dukaflow.git /root/dukabot

cd /root/dukabot
git config core.sshCommand \
  "ssh -i /root/.ssh/dukabot_deploy -o IdentitiesOnly=yes"

sudo bash deploy.sh --fresh
```
Amri hii ya fresh install itafungua `install.sh` na kusakinisha Docker kiotomatiki kama haipo.
1. Chagua **`1` (New Install)**.
2. Ingiza `BOT_TOKEN`, `ADMIN_IDS`, na `BACKUP_PASSPHRASE` *(au Enter itengeneze nenosiri imara — lihifadhi!)*.
3. Kwenye Telegram tuma **`/admin` → System & Backup → Store & Payment Setup**.

*(Kwa HTTPS/Mini App `/app` na `/api/shop`, endesha `bash caddy.sh`.)*

### C. Njia Mbadala: Private Repo kwa HTTPS + Token (bila SSH)
1. GitHub → **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**.
2. Chagua repo **`Dukaflow`** pekee → Permissions: **Contents = Read and write**.
3. Kwenye VPS:
```bash
git clone https://github.com/Kabut27/Dukaflow.git /root/dukabot
# Username: Kabut27
# Password: <weka token yako>
cd /root/dukabot && sudo bash deploy.sh
```

### D. Washa Two-Way GitHub Auto-Sync (kila dakika 2)
Baada ya hatua B (ukishatiki **Allow write access** kwenye Deploy Key):
```bash
cd /root/dukabot
sudo bash setup_git_sync.sh
```

---

## ♻️ 2. Kuhamia VPS Mpya Bila Kupoteza Wateja (Migration)

### Njia A — Full Backup (Inayopendekezwa)
```bash
# 1. Kwenye VPS ya zamani:
cd /root/dukabot && bash deploy.sh --backup
# Chagua 2 (Full Migration Bundle — AES-256-GCM encrypted)

# 2. Tuma kwenda VPS mpya:
scp /root/dukabot_full_*.tar.gz root@IP_YA_VPS_MPYA:/root/
# Au kutoka simu (Termux):
# scp ~/storage/downloads/Telegram/dukabot_full_*.tar.gz root@IP_YA_VPS_MPYA:/root/

# 3. Kwenye VPS mpya:
mkdir -p /root/dukabot
tar -xzf /root/dukabot_full_*.tar.gz -C /root/dukabot
cd /root/dukabot && sudo bash deploy.sh --fresh
# Chagua 2 (Restore Backup) -> bonyeza Enter -> weka BACKUP_PASSPHRASE
```
Simamisha VPS ya zamani ili zisigongane (`409 Conflict`):
```bash
cd /root/dukabot && docker compose down
```

### Njia B — Clone GitHub + Hamisha `.env` na `data/`
```bash
# VPS ya zamani:
cd /root/dukabot && docker compose down
scp -r .env data root@IP_YA_VPS_MPYA:/root/dukabot/

# VPS mpya (baada ya git clone /root/dukabot):
cd /root/dukabot && sudo bash deploy.sh
```
> **Muhimu:** Hamisha `data/.redeem_secret` (au `REDEEM_SECRET`) pamoja na `data/esim_bot.db`.

---

## 🔄 3. Ku-update & Amri za Kila Siku
```bash
cd /root/dukabot
sudo bash deploy.sh               # Pull + AST + build + tests + rollback
sudo bash deploy.sh --no-pull     # Deploy local bila pull
sudo bash deploy.sh --backup      # Tengeneza backup
docker compose ps                 # Hali ya bot
docker compose logs -f --tail=50  # Logs
docker compose restart            # Restart
```

### Logs za Auto-Sync
```bash
journalctl -u dukabot-git-sync.service -n 30 --no-pager
systemctl status dukabot-git-sync.timer
```

---

## 🗑️ 4. Ku-uninstall DukaBot Pekee
```bash
systemctl disable --now dukabot-git-sync.timer 2>/dev/null || true
cd /root/dukabot && docker compose down --rmi local --volumes --remove-orphans
rm -rf /root/dukabot
```
