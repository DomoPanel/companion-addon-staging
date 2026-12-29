# Notas de versión — DomoPanel Companion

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
