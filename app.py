import streamlit as st
import googlemaps
import requests
import pandas as pd
import io
import math
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from bisect import bisect_right
import plotly.graph_objects as go
from plotly.subplots import make_subplots

# 1. Configuración de la página
st.set_page_config(page_title="Telemetría de Ruta", page_icon="🚴")
st.title("Estimador de Consumo y Viento por Tramos")

# 2. Cargar API Key de forma segura desde los secretos de Streamlit
try:
    GMAPS_API_KEY = st.secrets["GMAPS_API_KEY"]
except KeyError:
    st.error("Falta configurar la GMAPS_API_KEY en los Secrets de Streamlit.")
    st.stop()

gmaps = googlemaps.Client(key=GMAPS_API_KEY)

# El servidor de Streamlit puede estar en otra zona horaria (normalmente UTC)
ZONA = ZoneInfo("Europe/Madrid")

# --- FUNCIONES AUXILIARES ---
def calcular_bearing(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(math.radians, [lat1, lon1, lat2, lon2])
    dlon = lon2 - lon1
    x = math.sin(dlon) * math.cos(lat2)
    y = math.cos(lat1) * math.sin(lat2) - (math.sin(lat1) * math.cos(lat2) * math.cos(dlon))
    initial_bearing = math.atan2(x, y)
    return (math.degrees(initial_bearing) + 360) % 360

def obtener_previsiones(puntos):
    """Pide en una sola llamada la previsión horaria de todos los puntos (lat, lon)."""
    params = {
        "latitude": ",".join(f"{lat:.4f}" for lat, _ in puntos),
        "longitude": ",".join(f"{lon:.4f}" for _, lon in puntos),
        "hourly": "wind_speed_10m,wind_direction_10m,wind_gusts_10m",
        "forecast_days": 16,
        "timeformat": "unixtime",
    }
    respuesta = requests.get("https://api.open-meteo.com/v1/forecast", params=params, timeout=30)
    respuesta.raise_for_status()
    datos = respuesta.json()
    return datos if isinstance(datos, list) else [datos]

def viento_en_instante(prevision, momento):
    """Interpola el viento al minuto exacto. Devuelve (velocidad, dirección, racha) o None."""
    horas = prevision["hourly"]["time"]
    t = momento.timestamp()
    i = bisect_right(horas, t) - 1
    if i < 0 or i + 1 >= len(horas):
        return None
    f = (t - horas[i]) / (horas[i + 1] - horas[i])

    vectores, rachas = [], []
    for j in (i, i + 1):
        vel = prevision["hourly"]["wind_speed_10m"][j]
        direccion = prevision["hourly"]["wind_direction_10m"][j]
        racha = prevision["hourly"]["wind_gusts_10m"][j]
        if vel is None or direccion is None or racha is None:
            return None
        rad = math.radians(direccion)
        vectores.append((vel * math.sin(rad), vel * math.cos(rad)))
        rachas.append(racha)

    # Se interpolan los vectores, no los grados (entre 350° y 10° está el norte, no el sur)
    x = vectores[0][0] * (1 - f) + vectores[1][0] * f
    y = vectores[0][1] * (1 - f) + vectores[1][1] * f
    return (math.hypot(x, y),
            (math.degrees(math.atan2(x, y)) + 360) % 360,
            rachas[0] * (1 - f) + rachas[1] * f)

def crear_flecha(lat, lon, dir_viento, longitud):
    """Segmentos de una flecha centrada en (lat, lon) que apunta HACIA donde sopla el viento.
    dir_viento es la dirección DESDE la que sopla (convención meteorológica)."""
    rumbo = math.radians((dir_viento + 180) % 360)
    escala_lon = 1 / math.cos(math.radians(lat))  # corrige la deformación de la longitud

    def desplazar(la, lo, angulo, d):
        return la + d * math.cos(angulo), lo + d * math.sin(angulo) * escala_lon

    cola = desplazar(lat, lon, rumbo, -longitud / 2)
    punta = desplazar(lat, lon, rumbo, longitud / 2)
    ala_izq = desplazar(*punta, rumbo + math.radians(150), longitud * 0.35)
    ala_der = desplazar(*punta, rumbo - math.radians(150), longitud * 0.35)

    puntos = [cola, punta, None, ala_izq, punta, ala_der, None]  # None corta la línea
    return ([p[0] if p else None for p in puntos],
            [p[1] if p else None for p in puntos])

# --- INTERFAZ DE USUARIO ---
col1, col2 = st.columns(2)
with col1:
    origen = st.text_input("Origen", placeholder="Ej. València")
    fecha_salida = st.date_input("Fecha de salida", datetime.now(ZONA).date())
with col2:
    destino = st.text_input("Destino", placeholder="Ej. Cullera")
    # Se guarda al abrir la app para que no cambie sola con cada interacción
    if "hora_inicial" not in st.session_state:
        st.session_state.hora_inicial = datetime.now(ZONA).time().replace(second=0, microsecond=0)
    hora_salida_input = st.time_input("Hora de salida", st.session_state.hora_inicial, step=300)

vel_media = st.number_input("Velocidad media estimada (km/h)", min_value=1.0, value=25.0, step=1.0)
evitar_peajes = st.checkbox("Evitar peajes de pago", value=False)

# --- BOTÓN Y LÓGICA DE CÁLCULO ---
if st.button("Analizar Ruta Dinámica", type="primary"):
    if not origen or not destino:
        st.warning("Por favor, introduce origen y destino.")
    else:
        with st.spinner('Calculando tiempos, elevación y vectores aerodinámicos...'):
            hora_actual_ruta = datetime.combine(fecha_salida, hora_salida_input, tzinfo=ZONA)
            
            # Petición a Google Maps (incluyendo la lógica de evitar peajes si la casilla existe)
            try:
                if 'evitar_peajes' in locals() and evitar_peajes:
                    directions = gmaps.directions(origen, destino, mode="driving", avoid="tolls")
                else:
                    directions = gmaps.directions(origen, destino, mode="driving")
            except Exception as e:
                st.error(f"Error con Google Maps: {e}")
                st.stop()

            if not directions:
                st.error("No se encontró una ruta entre esos puntos.")
            else:
                pasos = directions[0]['legs'][0]['steps']
                elevacion_total = 0
                
                st.subheader("Resultados de la Telemetría de Alta Resolución")
                
                # --- 1. PREPARACIÓN DE LA RUTA GEOMÉTRICA ---
                poly_str = directions[0]['overview_polyline']['points']
                ruta_coords = googlemaps.convert.decode_polyline(poly_str)
                lats = [punto['lat'] for punto in ruta_coords]
                lngs = [punto['lng'] for punto in ruta_coords]
                
                # --- 2. CÁLCULO CONTINUO PARA GRÁFICAS (150 Puntos) ---
                muestras = 150  # Un punto en la gráfica aprox. cada 2 km en rutas largas
                datos_elevacion = gmaps.elevation_along_path(poly_str, samples=muestras)
                
                distancia_total_km = directions[0]['legs'][0]['distance']['value'] / 1000.0
                dist_por_muestra = distancia_total_km / (muestras - 1)
                
                x_dist = []
                y_elev = []
                y_wind = []
                horas_paso, rachas = [], []
                coords_muestras = []  # (lat, lon) de cada muestra
                viento_muestras = []  # (velocidad, dirección, rumbo de la ruta)
                
                elevacion_total = 0
                sin_datos = 0

                try:
                    previsiones = obtener_previsiones(
                        [(d['location']['lat'], d['location']['lng']) for d in datos_elevacion])
                except Exception as e:
                    st.error(f"Error con Open-Meteo: {e}")
                    st.stop()
                
                for i in range(muestras):
                    lat = datos_elevacion[i]['location']['lat']
                    lon = datos_elevacion[i]['location']['lng']
                    elev = datos_elevacion[i]['elevation']
                    
                    dist_acumulada = i * dist_por_muestra
                    x_dist.append(dist_acumulada)
                    y_elev.append(elev)
                    
                    # Sumar desnivel positivo continuo
                    if i > 0:
                        desnivel = max(0, elev - y_elev[i-1])
                        elevacion_total += desnivel
                        
                    # Rumbo (bearing) de alta resolución entre puntos cercanos
                    if i < muestras - 1:
                        next_lat = datos_elevacion[i+1]['location']['lat']
                        next_lon = datos_elevacion[i+1]['location']['lng']
                        bearing = calcular_bearing(lat, lon, next_lat, next_lon)
                    else:
                        prev_lat = datos_elevacion[i-1]['location']['lat']
                        prev_lon = datos_elevacion[i-1]['location']['lng']
                        bearing = calcular_bearing(prev_lat, prev_lon, lat, lon)
                    
                    # Viento previsto en este punto, a la hora exacta de paso
                    hora_estimada = hora_actual_ruta + timedelta(hours=dist_acumulada / vel_media)
                    viento = viento_en_instante(previsiones[i], hora_estimada)
                    if viento is None:
                        sin_datos += 1
                        viento = (0, 0, 0)
                    vel_viento_actual, dir_viento_actual, racha_actual = viento
                    horas_paso.append(hora_estimada)
                    rachas.append(racha_actual)
                    
                    # El ángulo relativo se calcula SIEMPRE, adaptándose a las curvas
                    angulo_relativo = math.radians(dir_viento_actual - bearing)
                    viento_en_contra = vel_viento_actual * math.cos(angulo_relativo)
                    y_wind.append(viento_en_contra)
                    coords_muestras.append((lat, lon))
                    viento_muestras.append((vel_viento_actual, dir_viento_actual, bearing))

                # --- 3. DIBUJAR LA GRÁFICA INTERACTIVA ---
                fig = make_subplots(specs=[[{"secondary_y": True}]])
                # shape='spline' suaviza las líneas para un acabado más profesional
                fig.add_trace(go.Scatter(x=x_dist, y=y_elev, name="Elevación (m)", fill='tozeroy', mode='lines', line=dict(color='rgba(150, 150, 150, 0.8)', shape='spline')), secondary_y=False)
                fig.add_trace(go.Scatter(x=x_dist, y=y_wind, name="Viento en contra (km/h)", mode='lines', line=dict(color='red', width=2, shape='spline')), secondary_y=True)
                
                fig.update_layout(title_text="Telemetría Continua: Elevación vs Viento", hovermode="x unified")
                fig.update_xaxes(title_text="Distancia recorrida (km)")
                fig.update_yaxes(title_text="Elevación (m)", secondary_y=False)
                fig.update_yaxes(title_text="Viento (km/h) [+ Contra / - A favor]", secondary_y=True)
                
                st.plotly_chart(fig, use_container_width=True)

                # --- 4. MAPA CON HOVER SINCRONIZADO ---
                hover_texts = []
                # Cada punto del trazado toma la muestra que le corresponde por distancia
                recorrido = [0.0]
                for i in range(1, len(lats)):
                    dx = (lngs[i] - lngs[i-1]) * math.cos(math.radians(lats[i]))
                    recorrido.append(recorrido[-1] + math.hypot(dx, lats[i] - lats[i-1]))
                for i in range(len(lats)):
                    idx_aprox = round(recorrido[i] / (recorrido[-1] or 1) * (muestras - 1))
                    viento_redondeado = round(y_wind[idx_aprox], 1)
                    tipo_viento_hover = "Viento en contra" if viento_redondeado > 0 else "Viento a favor"
                    
                    texto = (f"📍 Elevación: {round(y_elev[idx_aprox], 1)}m<br>"
                             f"💨 {tipo_viento_hover}: {abs(viento_redondeado)} km/h<br>"
                             f"📏 Km estimado: {round(x_dist[idx_aprox], 1)}<br>"
                             f"🕒 Paso: {horas_paso[idx_aprox].strftime('%H:%M')}")
                    hover_texts.append(texto)

                fig_mapa = go.Figure(go.Scattermap(
                    mode="lines+markers",
                    lon=lngs,
                    lat=lats,
                    line=dict(width=4, color='#333333'),
                    marker=dict(size=4, opacity=0),
                    name="Ruta",
                    text=hover_texts,
                    hoverinfo="text"
                ))
                
                # Flechas de viento: unas 20 repartidas a lo largo de la ruta
                extension = max(max(lats) - min(lats),
                                (max(lngs) - min(lngs)) * math.cos(math.radians(sum(lats)/len(lats))),
                                0.02)  # tamaño de la ruta en grados
                vel_maxima = max(v for v, _, _ in viento_muestras) or 1
                categorias = {
                    "Viento en contra": "#D7191C",
                    "Viento lateral": "#F57C00",
                    "Viento a favor": "#1A9641",
                }
                flechas = {nombre: {"lat": [], "lon": [], "text": []} for nombre in categorias}
                paso_flecha = max(1, muestras // 20)

                for i in range(paso_flecha // 2, muestras, paso_flecha):
                    velocidad, direccion, rumbo = viento_muestras[i]
                    if velocidad <= 0:
                        continue
                    componente = math.cos(math.radians(direccion - rumbo))
                    if componente > 0.5:        # hasta 60° de frente
                        nombre = "Viento en contra"
                    elif componente < -0.5:     # hasta 60° por detrás
                        nombre = "Viento a favor"
                    else:
                        nombre = "Viento lateral"

                    # Más viento, flecha más larga
                    longitud = extension * 0.06 * (0.5 + 0.5 * velocidad / vel_maxima)
                    f_lats, f_lons = crear_flecha(*coords_muestras[i], direccion, longitud)
                    texto = (f"🕒 {horas_paso[i].strftime('%H:%M')}<br>"
                             f"💨 {nombre}: {velocidad:.1f} km/h (rachas {rachas[i]:.0f})<br>"
                             f"🧭 Sopla desde {round(direccion)}°<br>"
                             f"📏 Km {round(x_dist[i], 1)}")
                    flechas[nombre]["lat"] += f_lats
                    flechas[nombre]["lon"] += f_lons
                    flechas[nombre]["text"] += [texto] * len(f_lats)

                for nombre, color in categorias.items():
                    if flechas[nombre]["lat"]:
                        fig_mapa.add_trace(go.Scattermap(
                            mode="lines",
                            lat=flechas[nombre]["lat"],
                            lon=flechas[nombre]["lon"],
                            text=flechas[nombre]["text"],
                            hoverinfo="text",
                            line=dict(width=3, color=color),
                            name=nombre
                        ))
                
                if sin_datos:
                    st.warning(f"{sin_datos} de {muestras} puntos no tienen previsión para esa fecha y hora: ahí no se dibujan flechas y la gráfica marca 0.")
                
                fig_mapa.update_layout(
                    title_text="Mapa Interactivo de la Ruta",
                    map_style="open-street-map",
                    map_zoom=max(3, min(13, math.log2(360 / extension) - 0.7)),
                    map_center={"lat": sum(lats)/len(lats), "lon": sum(lngs)/len(lngs)},
                    margin={"r":0, "t":40, "l":0, "b":0},
                    height=500,
                    legend=dict(orientation="h", y=0, x=0, bgcolor="rgba(255,255,255,0.85)",
                                font=dict(color="#222222"))
                )
                st.plotly_chart(fig_mapa, use_container_width=True)
                
                # --- 5. TEXTOS DESPLEGABLES (Navegación pura) ---
                st.markdown("### Detalles por tramo")
                hora_paso_actual = hora_actual_ruta
                for paso in pasos:
                    distancia_km = paso['distance']['value'] / 1000.0
                    tiempo_tramo_horas = distancia_km / vel_media
                    instruccion_limpia = re.sub(r'<[^>]+>', '', paso['html_instructions'])
                    
                    with st.expander(f"⏱️ {hora_paso_actual.strftime('%H:%M')} | {instruccion_limpia} ({paso['distance']['text']})"):
                        st.markdown(f"**Indicación GPS:** Continúa por esta vía durante {paso['distance']['text']}.")
                    
                    hora_paso_actual += timedelta(hours=tiempo_tramo_horas)
                
                st.success(f"**Desnivel positivo total:** {round(elevacion_total, 1)} m | **Hora estimada de llegada:** {hora_paso_actual.strftime('%H:%M')}")
# --- 6. EXPORTAR A EXCEL ---
                # Crear una tabla (DataFrame) con los datos continuos de la ruta
                df_telemetria = pd.DataFrame({
                    "Hora de paso": [h.strftime('%d/%m %H:%M') for h in horas_paso],
                    "Distancia Acumulada (km)": [round(x, 2) for x in x_dist],
                    "Elevación (m)": [round(y, 1) for y in y_elev],
                    "Viento en contra (km/h)": [round(v, 1) for v in y_wind],
                    "Velocidad del viento (km/h)": [round(v, 1) for v, _, _ in viento_muestras],
                    "Dirección de origen (°)": [round(d) for _, d, _ in viento_muestras],
                    "Rachas (km/h)": [round(r, 1) for r in rachas]
                })
                
                # Crear el archivo Excel en la memoria del servidor
                buffer = io.BytesIO()
                with pd.ExcelWriter(buffer, engine='openpyxl') as writer:
                    df_telemetria.to_excel(writer, index=False, sheet_name='Telemetria')
                
                # Mostrar el botón de descarga en la web
                st.markdown("### Descarga de Datos")
                st.download_button(
                    label="📥 Descargar Telemetría en Excel (.xlsx)",
                    data=buffer.getvalue(),
                    file_name=f"telemetria_{origen}_a_{destino}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                )
