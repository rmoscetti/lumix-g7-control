# Lumix G7 — Guida all'uso corretto

Ogni comando descritto in questa guida è stato verificato su una
Panasonic DMC-G7 reale (firmware D2.80) prima di essere documentato.
Sono elencati solo i valori che la fotocamera dichiara come disponibili
(allmenu/curmenu): non inventare valori Panasonic.

## Regole comuni

- Fotocamera su modalità di esposizione **M** per i test delle
  impostazioni.
- **Nessuna scrittura automaticamente ritentata**: se un setter va in
  timeout o risponde in modo ambiguo, rileggere il valore corrente con il
  getter corrispondente per capire se la modifica è stata applicata.
  Mai riscrivere alla cieca.
- Ogni modifica deve essere **reversibile**: leggere il valore iniziale,
  impostare il nuovo valore una sola volta, rileggere per conferma,
  ripristinare il valore iniziale, rileggere per verificare.
- Ciclo di lavoro consigliato (valido per ogni impostazione):

  ```python
  from lumix_g7 import LumixCamera

  with LumixCamera("192.168.54.1") as camera:
      initial = camera.get_iso()          # 1. valore iniziale
      result = camera.set_iso(1600)       # 2. una sola scrittura
      assert result.result == "ok"
      applied = camera.get_iso()          # 3. conferma applicazione
      assert applied.raw_value == "1600"
      camera.set_iso(initial.iso)         # 4. ripristino
      restored = camera.get_iso()         # 5. verifica ripristino
      assert restored.raw_value == initial.raw_value
  ```

- Nessun comando di cattura, video o streaming: il progetto non li usa.

## ISO

Getter: `get_iso() -> IsoSetting` (con `iso`, `automatic`, `raw_value`).

Setter: `set_iso(value)`. Valori accettati: **solo quelli realmente
applicabili**, verificati con sweep sulla G7 con passo ISO 1/3 EV.
Disponibili come costanti del pacchetto:

```python
from lumix_g7 import ISO_SENSITIVITIES, ISO_AUTO_VALUES

# {200, 250, 320, 400, 500, 640, 800, 1000, 1250, 1600, 2000, 2500, 3200,
#  4000, 5000, 6400, 8000, 10000, 12800, 16000, 20000, 25600}
print(sorted(ISO_SENSITIVITIES))
# {"auto"}
print(ISO_AUTO_VALUES)
```

- `set_iso(1600)` — intero.
- `set_iso("800")` — anche stringa numerica.
- `set_iso("auto")` — automatico.
- Valori rifiutati con `ValueError` (la fotocamera li cambierebbe o li
  ignorerebbe, quindi non sono supportati):
  - `100`, `125`, `160` — sotto l'ISO base 200, la G7 li porta a 200;
  - `i_iso` — accettato ma ignorato dalla fotocamera (resta `auto`);
  - qualsiasi valore non dichiarato (es. `1300` è solo un valore mostrato
    dal display quando l'ISO Auto calcola la scena).

### Comportamento verificato (sweep, G7 reale)

Con passo ISO **1/3 EV** (impostazione attuale) tutti i valori supportati
si applicano esattamente. Con passo **1 EV** i valori a 1/3 di stop
verrebbero arrotondati allo stop pieno dalla fotocamera: la libreria non
fa arrotondamenti automatici nascosti — rileggere sempre con `get_iso()`
e usare `raw_value` come verità.

Comando CGI inviato: `cam.cgi?mode=setsetting&type=iso&value=<valore>`.
Nessun retry automatico sulla scrittura.

## Velocità otturatore

Getter: `get_shutter_speed() -> ShutterSpeedSetting` (con `raw_value`,
`display_value`, `seconds`, `bulb`).

Setter: `set_shutter_speed(value)`. Accetta i tempi **realmente
applicabili**, verificati con sweep + controllo display fisico sulla G7:
- stringa display: `"1000"` (1/1000 s), `"2s"`, `"1.3s"` … `"50s"`;
- raw Panasonic: `"2560/256"` (1/1000 s), `"-256/256"` (2 s).

Mappatura completa (solo lettura, incluse le voci non applicabili):
`SHUTTER_DISPLAY_BY_RAW`. Valori esclusi dal setter:
`SHUTTER_SPEED_UNSUPPORTED` (1/5000…1/16000 e Bulb).

### Risultati verificati sulla G7 (display fisico come verità)

- **Tempi applicati esattamente: 1/4000 … 1 s** (tutti i terzi di stop:
  1/1300, 1/1000, 1/500, 1/125, ecc.) e **1.3 s … 50 s** (tempi lunghi).
- **Limite massimo reale: 1/4000**. Ogni scrittura più veloce
  (1/5000, 1/6400, 1/8000, 1/10000, 1/13000, 1/16000) risponde `ok` ma
  la fotocamera **clampa a 1/4000** — il setter le rifiuta con
  `ValueError` invece di arrotondare in silenzio.
- **Quirk importante**: dopo una scrittura sopra il limite reale, il
  valore restituito da `getsetting&type=shtrspeed` NON è prova che il
  tempo sia stato applicato (lo sweep restituiva "esatto" per 1/13000
  che sul display era 1/4000). Il display è la verità.
- **Tempi lunghi**: accettati e scritti in forma firmata (`-256/256`),
  come GMaster; la G7 li riporta in forma non firmata a 16 bit
  (`65280/256`). `get_shutter_speed` normalizza automaticamente al
  formato firmato (verificato sul display: `65280/256` = 2").
- **Bulb (B)**: fuori scope, verifica separata in programma.

Regola pratica: dopo `set_shutter_speed(...)`, rileggere sempre con
`get_shutter_speed()` e, per i casi limite, controllare il display
fisico.

## Diaframma (apertura)

Getter: `get_aperture() -> ApertureSetting` (con `raw_value`, `f_number`).

Setter: `set_aperture(value)` — accetta display (`"8"`, `"5.6"`), chiave
raw (`1536`, `"1536"`) o frazione (`"1536/256"`). Valori disponibili:
`APERTURE_BY_KEY` (24 chiavi, f/1.7 … f/22).

- CGI: `cam.cgi?mode=setsetting&type=focal&value=<chiave>/256`.
  **Importante**: la G7 rifiuta con `err_param` il formato chiave nuda
  (`value=1536`) usato da GMaster; il formato frazione è quello di
  libgphoto2 e funziona.
- Il range realmente applicabile dipende da **obiettivo e focale
  corrente** (lens info: open/closed aperture): i valori sotto
  l'apertura massima dell'obiettivo alla focale attuale vengono clampati
  al bordo (verificato: f/1.7…f/4.0 → f/4.1 alla focale del test).
  Quindi **non** esiste una tabella universale della G7.
- **Display nominale**: il raw Panasonic codifica uno step fotografico
  nominale. Verificato sul display fisico: `1280/256` mostra **5.6**
  mentre la formula `2^(key/512)` dà ~5.7. `get_aperture()` preferisce
  quindi la tabella nominale per i raw noti; la formula resta solo come
  fallback tecnico per chiavi non note (es. `1042/256` → f/4.1).

Regola pratica: dopo `set_aperture(...)`, rileggere sempre con
`get_aperture()`.

## Qualità immagine (JPEG/RAW)

Getter: `get_picture_quality() -> PictureQualitySetting` (con `raw_value`,
`includes_raw`, `includes_jpeg`, `jpeg_quality`).

Setter: `set_picture_quality(value)` — accetta solo i valori confermati
dalla G7 reale (`PICTURE_QUALITY_VALUES`):

- `"fine"` — JPEG Fine;
- `"standard"` — JPEG Standard;
- `"raw_fine"` — RAW + JPEG Fine;
- `"raw_standard"` — RAW + JPEG Standard;
- `"raw"` — RAW only.

- CGI: `cam.cgi?mode=setsetting&type=quality&value=<valore>`.
- Verificato sulla G7 (write `ok`, readback `getsetting` e curmenu
  concordi per tutti e 5 i valori); `mpo_fine`/`mpo_standard` sono
  dichiarati dall'allmenu ma disabilitati su questa camera
  (`enable="no"`) e quindi non accettati.
- `set_picture_quality` non scatta foto e non scrive file sulla SD: la
  qualità viene solo impostata; nessun retry automatico sulla scrittura.
- **Verifica fisica del capture (raw_fine)**: un singolo scatto remoto
  (`camcmd&value=capture`) con `raw_fine` ha prodotto su SD una coppia
  con **stesso numero file** (`100-0198.JPG` + `100-0198.RW2`, EXIF
  DMC-G7 con data dello scatto). La galleria della G7 **raggruppa la
  coppia in un'unica voce** mostrando solo il RAW (preview nera): il
  JPEG esiste ma non è visibile come voce separata. La numerazione
  RAW/JPEG usa sequenze proprie ma lo scatto accoppiato condivide il
  numero; non aspettarsi file con numeri consecutivi (es. nessun
  `100-0199` accanto al pair `100-0198`).
- **Osservazione tempi**: il comando `capture` risponde subito, ma i
  file compaiono sulla SD qualche minuto dopo (EXIF 15:59:02 contro
  comando 15:56:41) — lo scatto è asincrono, ri-verificare l'elenco
  dopo un'attesa.

Regola pratica: dopo `set_picture_quality(...)`, rileggere sempre con
`get_picture_quality()` (o `get_current_menu().find("menu_item_id_quality")`).

## White balance (preset semplici)

Getter: `get_setting("whitebalance") -> SettingValue` (con `raw_value`).

Setter: `set_white_balance(value)` — accetta solo i preset semplici
confermati dalla G7 reale (`WHITE_BALANCE_PRESETS`):

- `"auto"`, `"daylight"`, `"cloudy"`, `"shade"`, `"halogen"`, `"flash"`.

- CGI: `cam.cgi?mode=setsetting&type=whitebalance&value=<preset>`.
- Verificato sulla G7: sweep 6/6 (write `ok`, readback `getsetting` e
  curmenu concordi) + **verifica fisica completa sul display, preset per
  preset confermato dall'utente**:
  - `auto` → **AWB** (vista info; nel display base l'icona sparisce);
  - `daylight` → icona **sole**;
  - `cloudy` → icona **nuvoletta**;
  - `shade` → icona **casetta in ombra**;
  - `halogen` → icona **lampadina**;
  - `flash` → icona **fulmine**.
- `white_set1..4`, `daylight clousy` fine adjustment (opzione `0/0`) e
  `flash` `whitebalance` sono dichiarati dall'allmenu ma **non ancora
  supportati**: `ValueError`.
- Nessun retry automatico sulla scrittura; nessuno scatto necessario.

### Temperatura colore (Kelvin)

Setter: `set_white_balance_temperature(kelvin)`.

- Intervallo dichiarato dall'allmenu della G7 e verificato fisicamente:
  **2500..10000 K, step 100** (`WHITE_BALANCE_TEMPERATURE_MIN/MAX/STEP`);
  valori fuori intervallo o non multipli di 100 → `ValueError`.
- CGI: la G7 richiede **due scritture separate** (quirk verificato):
  1. `mode=setsetting&type=whitebalance&value=color_temp` (attiva il modo);
  2. `mode=setsetting&type=whitebalance&value=color_temp&value2=<kelvin>`
     (imposta il valore, esposto nel curmenu da
     `menu_item_id_whitebalance_color_temp`, attributo `option2`).

  Il comando combinato in un'unica richiesta, se inviato da un preset,
  viene accettato (`ok`) ma **silenziosamente ignorato**.
- Verifica fisica sulla G7 (display, confermato dall'utente): **2500K**,
  **5000K** e **10000K** mostrati a display; nel display base appare
  l'icona **K** (modo Kelvin), il numero compare nella vista info; la
  temperatura misurata della scena (es. `[5491]`) è un valore live
  indipendente dal valore impostato.
- Nessun retry automatico sulle scritture; nessuno scatto necessario.

Regola pratica: dopo `set_white_balance(...)`, rileggere sempre con
`get_setting("whitebalance")`.

## Messa a fuoco

- `set_focus_position(x, y)`: coordinate Panasonic raw in millesimi
  (0..1000). Area realmente impostabile misurata sulla G7: X 296..703,
  Y 278..721; valori fuori range vengono bloccati dal riquadro di messa a
  fuoco della fotocamera (es. richiesta 750,500 → confermata 703,500).
  La posizione confermata è in `FocusPosition.confirmed_x/confirmed_y`.
- `trigger_one_shot_autofocus()`: AF puntuale momentaneo, solo in MF.
- Nota storica — comando MF Assist **rimosso** dall'API: `asst_disp` con
  `value=off` e `value=pinp` (`cam.cgi?mode=camctrl&type=asst_disp&value=off|pinp&value2=mf_asst/0/0`)
  e `mf_assist` sono stati provati sulla nostra G7 (D2.80) e la camera ha
  risposto rispettivamente `err_reject` (entrambi gli `asst_disp`) e
  `err_non_support` (`mf_assist`); nessun effetto visibile. Derivavano da
  una libreria Panasonic di terze parti per un corpo diverso (DC2702).
  La prova è registrata in `tools/probes/asst_disp_g7.py` ed
  `e2e_focus_g7.py` (ora via CGI grezzo via `_transport`).

## Scatto fotografico

- `capture()`: **un solo scatto**. Invia `cam.cgi?mode=camcmd&value=capture`
  esattamente una volta e restituisce successo quando Panasonic risponde
  `ok`. Verificato sulla G7 reale (otturatore udito + file prodotto).
- Nessun retry automatico, mai: il comando **non è idempotente** (ogni
  `ok` è uno scatto fisico). Se la risposta va persa (timeout o errore di
  connessione) viene sollevata **`LumixCaptureUncertainError`**: la
  camera può aver scattato anche senza risposta, quindi non rispedire
  `capture()` alla cieca — verifica prima l'esito fisico.
- `capture()` non aspetta la comparsa del file e non fa polling: lo
  scatto è asincrono (la risposta CGI arriva anche ~2 minuti prima che il
  file sia leggibile), e il listing Wi-Fi (CDS/UPnP) è una cache con
  aggiornamento fortemente ritardato. Verifica dell'avvenuto scatto:
  otturatore/display, oppure download diretto dal server binario
  (porta 50001, file per nome es. `DO1000199.JPG`).
- Coppie JPG+RAW: stesso numero (`DO1000199.JPG` + `DO1000199.RW2`),
  galleria della camera le fonde in una voce (anteprima nera: mostra il
  RAW). Il contatore `remaincapacity` del display (es. `[5491]`) è una
  stima cache della camera, NON decrementa per ogni scatto.
- Il contenuto della foto dipende dalle impostazioni correnti: in M mode
  con esposizione estrema (es. 1/1300s f/5 ISO 800 in interno) uno scatto
  regolare risulta nero — non è un problema del comando.

## Stato della sessione

- `connect()` esegue la sequenza verificata: `req_acc`, `recmode`,
  `getstate` (con `cammode=rec`).
- Un keepalive `getstate` ogni 10 secondi è attivo di default. La sua
  necessità per la G7 è sotto verifica sperimentale (test passivo di 30
  minuti senza heartbeat in programma); prima di decidere se rimuoverlo,
  renderlo opzionale o allungarne l'intervallo verrà completato il test
  e il risultato documentato qui.
