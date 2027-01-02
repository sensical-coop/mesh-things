# Dar de alta un gateway Meshtastic

Pasos para que un nodo Meshtastic publique su malla en Mesh Things por MQTT: crear la malla en la consola, configurar el nodo en la app de Meshtastic y conectarle sensores.

## 1. Cuenta

1. Regístrate en la consola.
2. Verifica el email. Sin verificar, la plataforma no entrega las credenciales del broker (`403`).
3. Crea una API key en tu perfil. Se muestra una sola vez: guárdala.

## 2. Crear la malla en la consola

Cada campo de "Crear malla" corresponde a un ajuste del canal en la app de Meshtastic. Si no coinciden exactamente, la plataforma no puede descifrar los paquetes.

| Campo en la consola | Qué poner | Dónde está en la app de Meshtastic |
|---|---|---|
| Etiqueta | Cualquier nombre. Solo se muestra en la consola. | No existe en la app. |
| ID del canal | El nombre del canal, exacto, con mayúsculas y minúsculas. | Ajustes → Canales → el canal con Uplink → Nombre. Si está vacío, Meshtastic usa el nombre del preset de radio (normalmente `LongFast`). |
| PSK | La clave del canal en base64, copiada tal cual. | Ajustes → Canales → el canal → Key/PSK. |
| Añadir gateways automáticamente | Marcado, salvo que quieras dar de alta cada gateway a mano. | No existe en la app. |
| Fuente | Broker por defecto. | No existe en la app. Solo cambia si la malla llega desde otro broker MQTT. |

El ID del canal también aparece en el topic MQTT que publica el gateway: `msh/<región>/2/e/<ID del canal>/!<id del gateway>`.

### Recomendaciones

- Usa un canal privado con nombre propio, corto y sin espacios (por ejemplo `borjalab`).
- Genera la clave en la app con tamaño **256 bits** (AES-256; 128 bits también funciona). Son 44 caracteres en base64 terminados en `=`.
- No uses el canal público `LongFast` con la clave por defecto (`AQ==`) ni una clave vacía:
  - Cualquiera puede descifrarlas, y solo un operador puede activar "Añadir gateways automáticamente" con ellas.
  - Si dos mallas tienen el mismo canal y la misma PSK, el descubrimiento no sabe a cuál pertenece el gateway y no registra ninguno.

### Cómo se registra el gateway

- **Automático:** con "Añadir gateways automáticamente" activado, el primer paquete que se descifra con la PSK de una sola malla registra su gateway. No ocurre si ese nodo ya es gateway permitido de otra malla, o si fue rechazado antes en esta.
- **Manual:** `POST /devices` con `{"node_id": "!19ba4462", "mesh_id": "<id>", "is_gateway": true}`.

Mientras el gateway no esté registrado en ninguna malla, sus paquetes no se guardan.

## 3. Credenciales del broker

Cada malla puede tener su propio login, que usan todos sus gateways. Con él, cada gateway solo puede publicar sus propios paquetes. La consola web no lo muestra; se crea en la API con tu API key y el ID de la malla:

```bash
curl -X POST -H "Authorization: Bearer <api-key>" https://<instancia>/meshes/<id de la malla>/gateway-broker
```

La misma dirección con `GET` lo devuelve de nuevo. Otro `POST` cambia la contraseña y desconecta los gateways de la malla hasta que pongas la nueva en cada uno.

O con el cliente Python:

```bash
MESH_THINGS_URL=https://<instancia> MESH_THINGS_API_KEY=<api-key> \
  python server/mesh_things/examples/registry_gateway_broker.py --mesh-id <id de la malla> --create --show-password
```

Devuelve host, puerto, TLS, usuario y contraseña. Si al crearlo recibes un `404`, la instancia no tiene broker para gateways: el administrador debe rellenar `REGISTRY__EMQX_API_URL` y su clave, con `MQTT_BRIDGE__BROKER` apuntando a un hostname público. Un `409` significa que la malla llega desde una fuente, así que sus gateways no usan este broker.

## 4. Configurar el nodo en la app de Meshtastic

Los nombres de los menús pueden variar según la versión de la app y del firmware.

### Canal

Ajustes → Canales → canal de la malla:

- **Nombre** y **PSK**: los mismos que en la consola.
- **Uplink**: activado.
- **Downlink**: desactivado. La plataforma no envía nada al nodo.

Todos los nodos de la malla deben tener el mismo canal. Lo más sencillo es compartirlo con el QR o la URL de canales.

### LoRa

Ajustes → LoRa → **OK to MQTT** activado. Desde el firmware 2.5, si está desactivado los nodos piden que no se suban sus paquetes y solo llegan los del propio gateway. Actívalo también en los nodos sensores.

### Conexión a internet

**Placas con WiFi (ESP32: Heltec V3, LILYGO T-Beam, Station G2...):**

- Ajustes → Red → WiFi activado, SSID y contraseña. Tiene que ser una red de 2.4 GHz.
- Tras el reinicio, muchas placas apagan el Bluetooth y se gestionan por la IP del nodo.

**Placas sin WiFi (nRF52840: RAK4631, T-Echo, Seeed Wio Tracker L1...):**

- Usa Ethernet si la placa lo tiene (por ejemplo, un RAK con el módulo RAK13800).
- Si no, usa **Proxy al cliente**: el móvil, conectado por Bluetooth y con la app abierta, reenvía los paquetes al broker. Sirve para probar, pero deja de publicar si el móvil se aleja, se queda sin batería o el sistema cierra la app (en iOS es frecuente).
- Para un gateway fijo, añade a la malla un nodo ESP32 con WiFi con el mismo canal y PSK. La placa sin WiFi queda como nodo sensor y el ESP32 sube sus paquetes.

### Módulo MQTT

Ajustes → Módulos → MQTT:

| Ajuste | Valor |
|---|---|
| MQTT activado | Sí |
| Dirección | `host:puerto` del broker (paso 3) |
| Usuario / Contraseña | Los del broker |
| TLS | El que indique el broker (sí con el puerto 8883) |
| Cifrado activado | Sí, para subir los paquetes cifrados con la PSK |
| Salida JSON | No |
| Root topic | El que viene por defecto (`msh/...`) |
| Proxy al cliente | Solo en placas sin WiFi ni Ethernet |

### Comprobar

- La app muestra MQTT conectado. Por USB, en el log del nodo (`meshtastic --noproto`), aparece la conexión al broker.
- En uno o dos minutos el gateway aparece en la malla de la consola, y después sus lecturas.

Si no aparece:

1. Comprueba que el nombre del canal y la PSK coinciden exactamente con los de la consola.
2. Comprueba que el broker acepta el login.

## 5. Sensores I2C (ejemplo: Wio Tracker L1)

El conector Grove de la Wio Tracker L1 es UART/I2C/GPIO y en Meshtastic funciona como I2C.

- El sensor tiene que estar en la lista de chips que Meshtastic detecta en su dirección I2C por defecto. Por ejemplo: BME280, BME680, BMP280, SHT31, SHTC3, AHT10/20, INA219/INA260, LPS22, MCP9808 o BH1750. La lista completa está en la [documentación de Telemetry](https://meshtastic.org/docs/configuration/module/telemetry/).
- Tiene que funcionar a 3,3 V.
- Lo más cómodo es un módulo Grove directo (por ejemplo, Grove BME680 o Grove SHT31).

Para activarlo:

1. Conecta el sensor con el nodo apagado y enciéndelo. El firmware lo detecta al arrancar.
2. Ajustes → Módulos → Telemetría → **Métricas ambientales** activado, con el intervalo de actualización (por ejemplo, 300 s).
3. Opcional: actívalo también para que se muestre en la pantalla.

Las lecturas viajan por LoRa como `environment_metrics`. La plataforma las guarda en el nodo como canales `environment_metrics.temperature`, `environment_metrics.relative_humidity`, etc.
