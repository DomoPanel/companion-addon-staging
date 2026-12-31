# Notas de versión — DomoPanel Companion

## v0.5.18

**🇪🇸 Español**
- **Auditoría de Salud (ITV) más completa:** ahora detecta también las actualizaciones pendientes de Home Assistant (Core, Sistema Operativo, Supervisor), complementos e integraciones/dispositivos, mostrándolas en el informe y teniéndolas en cuenta en tu puntuación de salud.
- **Mejoras de traducción al inglés:** avisos de la Auditoría ITV, comentarios del bloque `recorder: exclude` y notificaciones emergentes 100 % en el idioma elegido.

**🇬🇧 English**
- **More thorough Health Audit:** now also detects pending updates for Home Assistant (Core, OS, Supervisor), add-ons, and integrations/devices, listing them in your audit report and factoring them into your health score.
- **English localization improvements:** Health Audit warnings, `recorder: exclude` YAML comments, and toast notifications now fully match your selected language.

## v0.5.17

**🇪🇸 Español**
- **Actualizaciones mucho más rápidas y reconexión casi instantánea del túnel:** soporte para imágenes precompiladas (sin compilar en tu equipo) y reconexión inmediata de DomoPanel Connect al arrancar.
- **Nota al actualizar:** durante la actualización se interrumpirá momentáneamente el acceso remoto (DomoPanel Connect) unos segundos mientras el complemento se reinicia, pero **tu Home Assistant y tus automatizaciones seguirán funcionando con total normalidad**. Si actualizas en remoto, espera unos segundos y recarga la página.

**🇬🇧 English**
- **Much faster updates and near-instant tunnel reconnection:** prebuilt multi-arch images (no local compilation on your device) and immediate DomoPanel Connect reconnection on startup.
- **Update note:** remote access (DomoPanel Connect) will briefly disconnect for a few seconds while the add-on restarts, while **your Home Assistant and all automations continue running normally**. If updating remotely, wait a few seconds and reload the page.

## v0.5.16

- **Avisos de mantenimiento en la campanita de Home Assistant:** ahora recibirás directamente en las notificaciones de Home Assistant cualquier aviso de mantenimiento programado o incidente que afecte a tu hogar (en el idioma configurado en tu cuenta o en ese hogar), retirándose automáticamente cuando finaliza el mantenimiento.

## v0.5.15

- **Corrección crítica anti-autobaneo (`ip_bans.yaml`):** la autodetección HTTP/HTTPS local usa ahora `/manifest.json` (endpoint público de HA que devuelve `200 OK`) en lugar de `/api/` sin token, evitando que el filtro `ip_ban` de Home Assistant bloquee por error la IP interna del propio Add-on (`403 Forbidden`).
- **Compatible con HA 2026+:** se elimina el aviso innecesario de `trusted_proxies` en `configuration.yaml`.

## v0.5.14

- **Corrección de reconexión HTTPS en DomoPanel Connect:** si Home Assistant local usa HTTPS (p. ej. DuckDNS) y se reinicia, el túnel vuelve a autodetectar automáticamente `https://homeassistant:8123` al volver a arrancar, evitando el error `Server disconnected without sending a response`.
- **Seguridad:** el panel lateral del complemento pasa a requerir usuario administrador de Home Assistant (`panel_admin: true`).

## v0.5.13

- **Detección instantánea de versión actualizada:** el complemento reporta ahora su versión actual tanto en cada latido como en la cabecera de Ingress, desbloqueando el panel al instante tras actualizar sin tener que re-vincular.

## v0.5.12

- **Seguridad reforzada en acciones locales (Security by Design):** la creación de automatizaciones de Visión IA construye ahora el YAML localmente dentro del Add-on validando estrictamente cada entidad (`camera.*`, `binary_sensor.*`, `notify.*`) sin aceptar YAML libre desde el navegador, y el `shell_command` valida estrictamente la URL oficial de DomoPanel.

## v0.5.11

- **Corrección de `shell_command.domopanel_vision_ia`:** ahora invoca explícitamente `/bin/sh -c` con argumentos posicionales seguros para que Home Assistant ejecute correctamente la rotación de fotos y el envío a Visión IA sin error `[Errno 2] No such file or directory: '(ls'`.

## v0.5.10

- **Visión IA renombrado a `shell_command.domopanel_vision_ia`:** el instalador automático en `configuration.yaml` usa ahora `domopanel_vision_ia` (y sustituye limpiamente el antiguo `domopanel_ojo_ia` si ya existía), junto con la nueva Matriz 3×3 y enrutamiento inteligente al móvil HA.

## v0.5.9

- **Creación automática de automatizaciones de Visión IA en 1 clic:** ya no hace falta copiar y pegar YAML; pulsa un botón en cada cámara para crear o actualizar la automatización «Visión IA <cámara>» directamente en tu Home Assistant y recargarla al instante.

## v0.5.8

- **Tamaño real sin comprimir en todas las copias:** las copias locales y en la nube muestran ahora de forma uniforme el tamaño real de tus datos (sin hashes técnicos internos).

## v0.5.7

- **Visión IA más sencilla en 1 clic:** autodetección en vivo de tus cámaras (`camera.*`), sensores de movimiento (`binary_sensor.*`) y servicios de aviso (`notify.*`), además de instalación automática del `shell_command` en `configuration.yaml` con copia de seguridad previa.

## v0.5.6

- **Auditoría ITV (`recorder: exclude`) más completa:** ahora sugiere hasta los 10 dispositivos más ruidosos (desde el 1,5 % del total o más de 25.000 registros) indicando en cada línea el porcentaje y número de registros para que elijas fácilmente cuáles excluir.

## v0.5.5

- **Mensajes de estado simplificados:** textos más claros y limpios durante la subida y descarga de copias en la nube.

## v0.5.4

- **Subida y descarga cifrada optimizada a la nube europea:** las copias de configuración y de base de datos histórica se cifran en tu equipo y se transfieren de forma directa y segura a la nube europea de DomoPanel, mejorando velocidad y fiabilidad.

## v0.5.3

- **Copias locales 10× más rápidas:** las copias locales de configuración ya no vuelcan `home-assistant_v2.db` en segundo plano, completándose en pocos segundos.
- **Progreso real asíncrono (sin bloqueos de Ingress):** el botón de copia inicia el proceso en segundo plano y muestra cada paso en directo (copia local, empaquetado, subida en MB a Nube UE y pre-ITV de BD si se marcó).
- **Restauración directa desde copias de configuración en Nube UE:** ya puedes restaurar desde cualquiera de tus copias de configuración guardadas en la nube europea además de tus copias locales y tus copias completas verificadas con BD.

## v0.5.2

- **Progreso real en tiempo real al crear copias:** nuevo indicador paso a paso que muestra si la copia es de configuración o completa con base de datos histórica verificada.
- **Control estricto del checkbox de BD histórica:** en copias manuales solo se ejecuta la pre-ITV y subida de la base de datos histórica si marcas expresamente la casilla.
- **Subida a nube UE ampliada hasta 48 MB:** exclusión automática de binarios y cachés pesados (`.git`, `.esphome`, firmwares) y aviso explícito si alguna subida no se completa.
- **Restauración selectiva de copias verificadas de BD:** permite elegir exactamente qué copia completa verificada de la nube UE restaurar.

## v0.5.1

- **Configuración más limpia y sencilla:** se eliminan los interruptores antiguos y el campo de contraseña de copias en la pestaña *Configuración* del complemento. Todos los módulos se activan directamente desde tu panel web de DomoPanel y la clave local de tus copias se gestiona de forma automática y segura.
- **Versión visible actualizada:** el panel integrado muestra ahora siempre la versión real instalada del complemento.

## v0.5.0

- **Plan Backup Completo + Escudo BD (HA Local):** compatibilidad con hasta 30 copias cifradas en la nube europea, copia diaria verificada de la base de datos histórica y Recuperación de Emergencia en DomoPanel Cloud.
- **Restauración y punto «Deshacer» mejorados:** selector agrupado con opción de restaurar toda la configuración junto a la base de datos histórica, y caducidad automática a las 24 h del punto de deshacer para evitar restauraciones accidentales antiguas.
- **Programador más claro:** selección directa de días de la semana para copias diarias y visualización mejorada del estado de tus copias y auditorías ITV.
