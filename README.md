> **Entorno de pruebas (STAGING):** Este repositorio apunta por defecto a https://domohelper.com y utiliza el slug domopanel_companion_staging para poder convivir en paralelo con el complemento de producción.
> Para uso normal, instala el repositorio oficial: **https://github.com/domopanel/companion-addon**
# DomoPanel Companion — Complemento oficial para Home Assistant

Núcleo modular y complemento oficial de **DomoPanel** para hogares con Home Assistant local (Raspberry Pi, Mini PC, HA Green/Yellow o Linux):

- **Asistente paso a paso (Ingress):** comprueba en vivo tu Home Assistant, autodetecta si usas HTTP o HTTPS local (convive con DuckDNS + Let's Encrypt sin instalar certificados), añade opcionalmente `trusted_proxies` con copia `.bak` previa y vincula tu hogar con un código corto `DP-XXXX`.
- **Vigilante 24/7:** latido cifrado saliente cada 60 s con alertas externas de caída de luz/Internet y salud preventiva (disco, tamaño de `home-assistant_v2.db`, RAM y temperatura).
- **Backups cifrados incrementales y Restauración Granular:** restaura solo automatizaciones (sin reiniciar HA ni perder historial), dashboards, `configuration.yaml` o un complemento concreto, siempre con botón automático **«Deshacer»**.
- **Auditoría de Salud («ITV») y Copiloto IA:** analiza entidades ruidosas, huérfanas, integraciones HACS y errores recientes vía API REST nativa (sin `secrets.yaml` ni `ha-mcp`).
- **Visión IA (cámaras):** puente local + Blueprint `blueprints/ojo_ia_camera_alert.yaml` con referencias guardadas solo en tu casa y alertas por gravedad (`ignore`, `info`, `warning`, `critical`).

> **Nota de independencia:** DomoPanel es un servicio independiente compatible con Home Assistant®, no afiliado ni respaldado por Open Home Foundation ni Nabu Casa.
