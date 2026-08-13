# Lumix G7 — note d'uso e verifiche

Questo documento raccoglie i dettagli emersi durante i test sulla
Panasonic DMC-G7 con firmware D2.80. Il README è il manuale dell'API;
qui restano soprattutto i comportamenti della fotocamera che è utile
ricordare quando si fanno prove reali o si interpreta il protocollo.

I test di esposizione sono stati eseguiti con la ghiera su **M**. Non è
una regola del protocollo: in altre modalità la fotocamera può limitare o
modificare alcune impostazioni.

## Regola generale per le scritture

La libreria non ritenta automaticamente le scritture. Per le impostazioni
semplici conviene:

1. leggere il valore corrente;
2. scrivere il nuovo valore;
3. rileggere per verificare cosa è stato applicato;
4. se il test lo richiede, ripristinare il valore iniziale.

Esempio con ISO:

```python
from lumix_g7 import LumixCamera

with LumixCamera("192.168.54.1") as camera:
    initial = camera.get_iso()

    camera.set_iso(1600)
    assert camera.get_iso().raw_value == "1600"

    camera.set_iso(initial.raw_value)
    assert camera.get_iso().raw_value == initial.raw_value
```

Questo schema non vale alla lettera per tutte le operazioni. Il Kelvin usa
due scritture; `set_focus_position()` restituisce direttamente le coordinate
confermate; `capture()` non va ritentato alla cieca.

## ISO

API:

```text
get_iso() -> IsoSetting
set_iso(value) -> CommandResult
```

Valori esposti:

```text
200, 250, 320, 400, 500, 640, 800, 1000, 1250, 1600, 2000, 2500,
3200, 4000, 5000, 6400, 8000, 10000, 12800, 16000, 20000, 25600
auto
```

Sono accettati sia gli interi sia le stringhe numeriche. Le stringhe vengono
normalizzate prima della richiesta (`"0800"` diventa `"800"`).

Comando:

```text
cam.cgi?mode=setsetting&type=iso&value=<valore>
```

### Valori che è utile sapere che non sono esposti

- 100, 125 e 160: sulla G7 testata finiscono a ISO 200;
- `i_iso`: la richiesta viene accettata, ma la fotocamera resta in auto.

Questi casi sono rifiutati dalla libreria perché una risposta `ok` non
corrisponderebbe al valore richiesto.

Con passo ISO 1/3 EV, tutti i valori esposti sopra sono stati applicati
correttamente. Con passo 1 EV la fotocamera può riportare i terzi di stop
agli stop interi; per questo il readback resta importante.

## Velocità otturatore

API:

```text
get_shutter_speed() -> ShutterSpeedSetting
set_shutter_speed(value: str) -> CommandResult
```

Il setter accetta la stringa mostrata dalla fotocamera (`"60"`, `"2s"`,
`"1.3s"`) oppure la frazione Panasonic (`"1536/256"`, `"-256/256"`).

La tabella completa dei valori accettati è nel README. In codice, la mappa
completa è `SHUTTER_DISPLAY_BY_RAW`; i valori che il setter esclude sono in
`SHUTTER_SPEED_UNSUPPORTED`.

### Limite fisico verificato

La G7 testata applica al massimo 1/4000 s. Le richieste per 1/5000,
1/6400, 1/8000, 1/10000, 1/13000 e 1/16000 possono essere accettate ed
ecoate dal CGI, ma il display resta a 1/4000. Il setter le rifiuta.

Questo è uno dei casi in cui il readback CGI, da solo, può trarre in
inganno: durante lo sweep una richiesta superiore al limite poteva essere
riportata come se fosse stata applicata, mentre il display mostrava 1/4000.

Bulb è presente nella mappa raw ma non è parte dell'API 0.1.0.

### Tempi lunghi

I tempi da 1.3 s a 50 s vengono scritti in forma firmata. Per esempio:

```text
2 s -> -256/256
```

La G7 può restituire lo stesso valore come unsigned 16-bit:

```text
65280/256
```

`get_shutter_speed()` normalizza automaticamente il readback.

## Diaframma

API:

```text
get_aperture() -> ApertureSetting
set_aperture(value) -> CommandResult
```

Formati accettati:

```text
"5.6"
1280
"1280"
"1280/256"
```

`APERTURE_BY_KEY` contiene 24 chiavi note, da f/1.7 a f/22. Non significa
che ogni obiettivo possa usarle tutte: il limite reale dipende da obiettivo
e focale.

La scrittura CGI usa sempre:

```text
mode=setsetting&type=focal&value=<chiave>/256
```

Nei test sulla G7, inviare direttamente la chiave nuda al CGI ha prodotto
`err_param`. La libreria accetta comunque la chiave nuda come input Python
e la converte nel formato corretto prima della richiesta.

Su un obiettivo/focale di prova, richieste sotto il limite disponibile
(f/1.7..f/4.0) sono state portate dalla fotocamera al bordo effettivo
(~f/4.1).

Per le chiavi note `get_aperture()` usa il valore nominale della tabella
(f/5.6, f/8, ecc.). Per raw non noti usa una formula come fallback.

## Qualità immagine

Valori esposti:

```text
fine
standard
raw_fine
raw_standard
raw
```

Comando:

```text
cam.cgi?mode=setsetting&type=quality&value=<valore>
```

I cinque valori sono stati verificati con write, readback e menu corrente.

`mpo_fine` e `mpo_standard` compaiono nell'allmenu ma risultano disabilitati
sulla G7 testata; il setter non li accetta.

Un capture in `raw_fine` ha prodotto una coppia JPG + RW2 con lo stesso
numero file. La galleria della fotocamera ha mostrato la coppia come una
sola voce.

La disponibilità del file via Wi-Fi non va dedotta dal tempo di risposta di
`capture()`: durante i test il discovery/listing dei contenuti ha mostrato
ritardi e caching.

## White balance

### Preset

Valori esposti:

```text
auto
daylight
cloudy
shade
halogen
flash
```

I sei preset sono stati verificati anche sul display della fotocamera:

- `auto`: AWB;
- `daylight`: sole;
- `cloudy`: nuvola;
- `shade`: ombra;
- `halogen`: lampadina;
- `flash`: flash.

Comando:

```text
cam.cgi?mode=setsetting&type=whitebalance&value=<preset>
```

`white_set1..4` e la regolazione fine non sono esposti in 0.1.0.

`color_temp` non è un preset accettato da `set_white_balance()`. Il Kelvin
ha un metodo dedicato.

### Kelvin

```text
set_white_balance_temperature(kelvin)
```

Intervallo: **2500..10000 K**, passo **100 K**.

La G7 richiede due richieste distinte:

```text
mode=setsetting&type=whitebalance&value=color_temp
mode=setsetting&type=whitebalance&value=color_temp&value2=<kelvin>
```

Inviare solo la seconda richiesta partendo da un preset può restituire `ok`
senza cambiare davvero la temperatura. Il metodo esegue entrambe le
scritture.

2500 K, 5000 K e 10000 K sono stati verificati sul display.

Per controllare il valore numerico:

```python
camera.get_setting("whitebalance")  # deve indicare color_temp
item = camera.get_current_menu().find("menu_item_id_whitebalance_color_temp")
if item is not None:
    print(item.attributes.get("option2"))
```

## Messa a fuoco

### Posizione area AF

`set_focus_position(x, y)` usa:

```text
camctrl&type=touch_trace&value=start&value2=X/Y
camctrl&type=touch_trace&value=continue&value2=X/Y
camctrl&type=touch_trace&value=stop&value2=X/Y
```

Le coordinate sono unità raw Panasonic nel dominio 0..1000, non coordinate
normalizzate dell'intero fotogramma.

Con il selettore fisico su MF, la griglia misurata sulla G7 ha dato
un'area raggiungibile circa:

```text
X 296..703
Y 278..721
```

`500,500` è il centro verificato. Fuori dall'area raggiungibile la
fotocamera porta il riquadro al bordo. Il risultato dell'API contiene
`confirmed_x` e `confirmed_y`.

Durante gli sweep sono comparsi anche `err_reject` isolati quando la camera
era occupata; non vengono ritentati automaticamente.

### One-shot AF

`trigger_one_shot_autofocus()` invia:

```text
camcmd&value=oneshot_af
```

È stato verificato con il selettore fisico su MF. La lente mette a fuoco ma
il selettore/modalità focus non viene cambiato.

### MF assist

I tentativi `asst_disp` (`off` e `pinp`) e `mf_assist` sono stati provati
sulla DMC-G7 D2.80 e hanno restituito `err_reject` / `err_non_support`.
Per questo non esiste una API pubblica per chiudere o comandare MF Assist.

Le prove sono conservate nei probe dedicati.

## Scatto fotografico

`capture()` invia una sola volta:

```text
cam.cgi?mode=camcmd&value=capture
```

Un `ok` conferma che il CGI ha accettato il comando. Nei test reali lo
scatto è stato verificato fisicamente e il file è stato prodotto.

La richiesta non viene mai ritentata automaticamente.

### Esito incerto

Poiché lo scatto non è idempotente, questi casi generano
`LumixCaptureUncertainError`:

- timeout;
- errore di connessione;
- risposta non interpretabile come XML;
- XML senza un elemento `<result>` valido.

Negli ultimi due casi `cause` contiene il `LumixProtocolError` originale.

Un `err_*` Panasonic esplicito resta invece un `LumixCameraError`: in quel
caso il protocollo ha fornito un esito definito.

Dopo `LumixCaptureUncertainError` non chiamare di nuovo `capture()` alla
cieca. La fotocamera potrebbe aver già eseguito lo scatto.

### File

`capture()` non aspetta che il file sia disponibile e non fa polling.
Sulla G7 usata per i test, il discovery/listing dei contenuti Wi-Fi ha
mostrato ritardi significativi. Questo non dimostra che la scrittura fisica
sulla SD richieda lo stesso tempo.

File discovery e download non fanno parte dell'API 0.1.0.

## Sessione e keepalive

`connect()` esegue:

```text
req_acc
recmode
getstate
```

e accetta la sessione solo se `getstate` riporta `cammode=rec`.

Il keepalive predefinito è un `getstate` ogni 10 secondi. Se fallisce,
vengono eseguiti i retry configurati; dopo l'esaurimento la sessione passa a
`CONNECTION_LOST`.

La G7 è stata osservata anche rimanere connessa senza traffico per periodi
non brevi, quindi non è stato stabilito il minimo heartbeat necessario.
Per 0.1.0 resta il valore prudente di 10 secondi.

## Fuori scope in 0.1.0

Non fanno parte dell'API pubblica:

- video;
- live view / streaming;
- file discovery e download;
- Bulb;
- `white_set1..4`;
- WB fine adjustment;
- MF-assist display control.

I probe in `tools/probes/` restano materiale di verifica del protocollo e
non definiscono l'API pubblica.
