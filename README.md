# 🚀 DukaBot — Automated Digital Store Telegram Bot

**DukaBot** ni bot ya Telegram ya kuuza bidhaa za kidijitali kwa mfumo wa **Docker**. Imeundwa kwa muundo wa **Zero-Config** — unaweka `BOT_TOKEN` na `ADMIN_ID` pekee kwenye VPS, na mipangilio mingine yote unaisimamia moja kwa moja kutoka kwenye simu ndani ya Telegram.

---

## ✨ Uwezo Mkuu (Features)
* **Aina 3 za Bidhaa:** `ESIM` (QR + LPA + 1-Tap iOS), `CODE` (akaunti/vocha/serials), na `FILE` (`.hc`, `.npvt`, `.ovpn`, `.conf`, `.zip`, `.pdf`, n.k.).
* **Njia za Malipo:** Binance Pay & USDT (BEP20) *auto-verify*, Selcom Lipa Namba (TZS), Wallet, na Redeem Codes.
* **Usanidi Ndani ya Telegram (Hot-Reload):** Badilisha mipangilio yote kupitia `/admin -> System & Backup -> Store & Payment Setup` bila ku-restart Docker. API Keys zinahifadhiwa zikiwa *encrypted* (Fernet).
* **Backup za Telegram:** Ndani ya `/admin -> System & Backup -> Full Backup` unaweza kupakua **Full Backup** (Wateja + Data + `.env`) au **New Install Bundle** (Code pekee).

---

## 📱 1. Kupakia Faili Kutoka Simu (Termux) Kwenda VPS Mpya

Ukishapakua faili la `.tar.gz` kutoka Telegram kwenye simu yako, fungua **Termux** (kwenye simu, kabla ya kuingia SSH) na endesha:

### Maandalizi ya Mara ya Kwanza (Kama hujawahi kufanya kwenye Termux)
```bash
termux-setup-storage
pkg install openssh -y
```

### Kupakia Faili Kwenda `/root/` ya VPS Mpya
* **Kama faili lipo kwenye folda ya `Download/Telegram`:**
```bash
scp ~/storage/downloads/Telegram/dukabot_*.tar.gz root@IP_YA_VPS_MPYA:/root/
```
* **Kama faili lipo kwenye folda ya `Download` moja kwa moja:**
```bash
scp ~/storage/downloads/dukabot_*.tar.gz root@IP_YA_VPS_MPYA:/root/
```
*(Badilisha `IP_YA_VPS_MPYA` na IP halisi ya VPS yako, kisha weka password ya VPS.)*

---

## 🆕 2. VPS Mpya — Fresh Install (Duka Jipya)

1. Pakua **New Install Bundle** (`dukabot_new_xxxx.tar.gz`) kutoka Telegram (`/admin -> System & Backup -> Full Backup -> New Install Bundle`) au endesha `bash dukabotbackup.sh` (Chaguo 1).
2. Pakia faili hilo kwenye `/root/` ya VPS mpya (kwa amri ya Termux hapo juu).
3. Ingia kwenye VPS mpya (`ssh root@IP_YA_VPS_MPYA`) na endesha mstari huu mmoja:

```bash
mkdir -p ~/dukabot && tar -xzf /root/dukabot_new_*.tar.gz -C ~/dukabot && cd ~/dukabot && bash install.sh
```

4. **Kitakachotokea kiotomatiki:**
   * Script itakagua na kusakinisha **Docker** na **Docker Compose** kama hazipo.
   * Chagua **`1` (New Install)**.
   * Ingiza **`BOT_TOKEN`** na **`ADMIN_ID`**.
   * Bot itawaka ndani ya Docker. Fungua Telegram, tuma **`/admin`**, kisha nenda **`System & Backup -> Store & Payment Setup`** kuweka njia za malipo.

---

## ♻️ 3. VPS Mpya — Restore Backup (Kuendelea na Huduma & Wateja Wako)

1. Pakua **Full Backup** (`dukabot_full_xxxx.tar.gz`) kutoka Telegram (`/admin -> System & Backup -> Full Backup -> Full Backup`) au endesha `bash dukabotbackup.sh` (Chaguo 2).
2. Pakia faili hilo kwenye `/root/` ya VPS mpya (kwa amri ya Termux hapo juu).
3. Ingia kwenye VPS mpya (`ssh root@IP_YA_VPS_MPYA`) na endesha mstari huu mmoja:

```bash
mkdir -p ~/dukabot && tar -xzf /root/dukabot_full_*.tar.gz -C ~/dukabot && cd ~/dukabot && bash install.sh
```

4. **Kitakachotokea kiotomatiki:**
   * Script itakagua na kusakinisha **Docker** na **Docker Compose** kama hazipo.
   * Chagua **`2` (Restore Backup)**.
   * Kwenye swali la njia ya backup, bonyeza **`Enter`** tu (mafaili tayari yamefunguliwa ndani ya `~/dukabot`).
   * Bot itawaka na kuendelea na wateja, bidhaa, salio, na mipangilio yako yote. *(Kumbuka kusimamisha bot kwenye VPS ya zamani kwa `cd ~/dukabot && docker compose down` ili zisigongane.)*

---

## 🗑️ 4. Ku-uninstall DukaBot Pekee (Salama Kwa Huduma Zingine)

> **ONYO:** Hatua hii itafuta **DukaBot**, database yake, na mipangilio yake yote.
> **USALAMA:** Haigusi **Docker** wala bot/huduma nyingine zinazoendelea kufanya kazi kwenye VPS hii.

```bash
cd ~/dukabot && docker compose down --rmi local --volumes --remove-orphans
cd ~ && rm -rf ~/dukabot
```

---

## 🛠️ Amri Muhimu za Kila Siku
* **Kuona hali ya bot:** `cd ~/dukabot && docker compose ps`
* **Kuona logs za moja kwa moja:** `cd ~/dukabot && docker compose logs -f --tail=50`
* **Ku-restart bot:** `cd ~/dukabot && docker compose restart`
* **Kutengeneza backup na kuituma Telegram:** `cd ~/dukabot && bash dukabotbackup.sh`
