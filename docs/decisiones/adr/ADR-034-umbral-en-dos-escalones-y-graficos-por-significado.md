# ADR-034 — Umbral en dos escalones y gráficos con color por significado

**Estado:** Aceptada
**Fecha:** 2026-11-10 (completada el mismo día: una sola regla de color y rojo de velocidad)
**Relacionados / Excepciones:** Relacionados: ADR-013, ADR-016.

## Contexto

Cada indicador macro tiene una anotación escrita por el usuario: un umbral de nivel (con su dirección, "mayor que" o "menor que"), un umbral de velocidad sobre el cambio a 3 meses, un objetivo y una nota. Los gráficos de las tarjetas eran de un solo color: no mostraban qué zona es buena y cuál es mala, y obligaban a leer cada número.

El proceso de revisión trabaja con dos escalones: el umbral prende el **amarillo** y un segundo nivel, más allá, el **rojo**. Ese segundo nivel solo estaba escrito en el texto de la nota, donde el sistema no lo puede usar.

Además, algunos datos se publican con un decimal (inflación mensual, regla de Sahm): un valor igual al umbral es frecuente y tiene que contar como cruzado.

## Decisión

- **El rojo es un campo de la anotación** (`rojo_valor`): el segundo escalón del umbral de nivel, en la **misma dirección**. Solo existe si hay umbral y siempre está más allá de él; se valida al guardar. La carga inicial se hizo con un mapa explícito sacado a mano de cada nota (ADR-013); la nota nunca se lee al vuelo.
- **Comparación inclusiva opcional** (`umbral_inclusivo`): el umbral de nivel y el rojo comparan con ≥ / ≤ en vez de > / <. Por defecto, estricta.
- **El rojo de velocidad también es un campo** (`rojo_d3m_valor`): segundo escalón del umbral de velocidad, misma dirección y misma unidad que el cambio a 3 meses del indicador.
- **Una sola regla de color**, calculada en el servidor (`estado_indicador`), para el punto de la tarjeta, el gráfico, los semáforos del panel y el estado que acompaña a los umbrales de las tesis:
  1. dato vencido → gris;
  2. sin umbral de nivel ni de velocidad (indicador de contexto) → gris;
  3. nivel: pasado el rojo → rojo; pasado el umbral → amarillo; si no → verde;
  4. velocidad: lo mismo contra el cambio a 3 meses (comparación estricta);
  5. el color final es el peor de los dos;
  6. **el objetivo no cambia el color**: si se cumple, se muestra una marca aparte («✓ objetivo»).

  La dirección del umbral define qué lado es el malo. Reemplaza la regla anterior (verde solo con el objetivo cumplido, amarillo entre objetivo y umbral, rojo al cruzar el umbral).
- **El tipo de gráfico vive en el catálogo** (`indicadores_catalogo.grafico`): línea con zonas por defecto; barras con signo para los flujos que pueden ser positivos o negativos, indicando qué signo es el favorable.
- **Gráficos:**
  - bandas de fondo por zona (sin cruzar, pasado el umbral, pasado el rojo), líneas punteadas en el umbral, el rojo y el objetivo, con etiqueta;
  - último punto con su valor y su zona escritos;
  - si el umbral de velocidad está cruzado, el tramo de los últimos 3 meses resaltado;
  - barras verdes del lado favorable, rojas del otro y marcas grises en los ceros, con la línea del cero visible;
  - con el dato vencido, el gráfico se dibuja en gris con la marca escrita.
- **Paleta única de significado,** como tokens de CSS: verde = favorable, ámbar = alerta, rojo = mal, gris = sin umbral o dato vencido. **Nunca solo el color:** cada estado va con texto, signo o ▲▼ (daltonismo, impresión). La línea de la serie es neutra, porque el ámbar significa alerta.
- Se mantiene el SVG propio, sin librería de gráficos (ADR-016).

## Alternativas descartadas

- **Leer el rojo del texto de la nota:** heurística frágil; se rompe con cualquier cambio de redacción (ADR-013).
- **Operadores nuevos (≥ / ≤) en la dirección del umbral:** obliga a reconstruir la tabla y a tocar cada lugar que compara la dirección. La bandera cubre el caso sin cambiar la dirección.
- **Una librería de gráficos:** agrega una dependencia externa para algo que el componente propio ya resuelve.
- **Dos reglas** (una para el semáforo y otra para el gráfico): con el mismo valor mostraban colores distintos. Se probó durante unas horas y se descartó.
- **El objetivo como frontera del verde:** un indicador sin alerta se veía amarillo solo por no haber llegado al objetivo.

## Consecuencias

- Un indicador sin umbral es de contexto y queda gris: no cuenta para los semáforos.
- Los umbrales de una tesis siguen siendo propios de la tesis: su alerta puede diferir del color de la tarjeta, que se informa al lado.
- Los rojos de cambio a 12 meses no tienen campo: siguen en la nota y se revisan a mano.
