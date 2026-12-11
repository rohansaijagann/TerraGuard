import time
import datetime
import threading
from concurrent.futures import ThreadPoolExecutor
import requests

_ENV_CACHE = {}       # (lat_r, lon_r) -> (ts, data)
_FORECAST_CACHE = {}  # (lat_r, lon_r) -> (ts, data)
_INFLIGHT_LOCKS = {}  # key -> threading.Lock
_LOCKS_GUARD = threading.Lock()
_CACHE_TTL = 600      # 10 minutes
_HTTP_HEADERS = {"User-Agent": "TerraGuard/1.0 (Karnataka Agro-Telemetry)"}


def _get_lock(key):
    with _LOCKS_GUARD:
        if len(_INFLIGHT_LOCKS) > 512:
            _INFLIGHT_LOCKS.clear()
        lock = _INFLIGHT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _INFLIGHT_LOCKS[key] = lock
        return lock


def _get_cached(cache, key):
    entry = cache.get(key)
    if entry and (time.time() - entry[0]) < _CACHE_TTL:
        return entry[1]
    return None


def _set_cached(cache, key, value):
    if len(cache) > 256:
        cache.clear()
    cache[key] = (time.time(), value)


def _fetch_open_meteo_current(lat, lon):
    elevation = 600
    temp = 25.0
    humidity = 60
    wind_speed = 10.0
    is_water = False
    try:
        url_weather = (
            f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
            f"&current=temperature_2m,relative_humidity_2m,wind_speed_10m&timezone=auto"
        )
        response = requests.get(url_weather, headers=_HTTP_HEADERS, timeout=4.5)
        if response.status_code == 200:
            data = response.json()
            elevation = data.get('elevation', elevation)
            current = data.get('current', {})
            temp = current.get('temperature_2m', temp)
            humidity = current.get('relative_humidity_2m', humidity)
            wind_speed = current.get('wind_speed_10m', wind_speed)
            if elevation is not None and elevation < -5:
                is_water = True
    except Exception as e:
        print(f"Weather API error: {e}")
    return elevation, temp, humidity, wind_speed, is_water


def _fetch_open_meteo_rainfall(lat, lon):
    annual_rainfall = 1200
    monthly_rainfall = [0] * 12
    try:
        end_date = datetime.date.today() - datetime.timedelta(days=5)
        start_date = end_date - datetime.timedelta(days=365)
        url_rainfall = (
            f"https://archive-api.open-meteo.com/v1/archive?latitude={lat}&longitude={lon}"
            f"&start_date={start_date.isoformat()}&end_date={end_date.isoformat()}&daily=precipitation_sum"
        )
        response = requests.get(url_rainfall, headers=_HTTP_HEADERS, timeout=4.5)
        if response.status_code == 200:
            daily_precip = response.json().get('daily', {}).get('precipitation_sum', [])
            if daily_precip:
                clean_precip = [p if p is not None else 0 for p in daily_precip]
                annual_rainfall = sum(clean_precip)
                chunk_size = len(clean_precip) / 12.0
                for i in range(12):
                    start_idx = int(i * chunk_size)
                    end_idx = int((i + 1) * chunk_size)
                    monthly_rainfall[i] = round(sum(clean_precip[start_idx:end_idx]))
    except Exception as e:
        print(f"Rainfall API error: {e}")
    return annual_rainfall, monthly_rainfall


def _fetch_soilgrids(lat, lon):
    soil_ph = 6.5
    nitrogen = 180
    soc = 45
    try:
        url_soil = (
            f"https://rest.isric.org/soilgrids/v2.0/properties/query?lat={lat}&lon={lon}"
            f"&property=phh2o&property=nitrogen&property=soc&depth=0-5cm&value=mean"
        )
        response = requests.get(url_soil, headers=_HTTP_HEADERS, timeout=2.5)
        if response.status_code == 200:
            data = response.json()
            layers = data.get('properties', {}).get('layers', [])
            for layer in layers:
                prop_name = layer.get('name')
                depths = layer.get('depths', [])
                if depths:
                    mean_val = depths[0].get('values', {}).get('mean')
                    if mean_val is not None and mean_val > 0:
                        if prop_name == 'phh2o':
                            soil_ph = round(mean_val / 10.0, 1)
                        elif prop_name == 'nitrogen':
                            nitrogen = mean_val  # cg/kg
                        elif prop_name == 'soc':
                            soc = mean_val  # dg/kg
    except Exception as e:
        print(f"SoilGrids API error: {e}")
    return soil_ph, nitrogen, soc


def get_environmental_data(lat, lon):
    """
    Fetches live environmental data using free APIs in parallel with coordinate caching.
    - Elevation & Current Weather: Open-Meteo Forecast
    - Annual Rainfall: Open-Meteo Archive (Last 365 days)
    - Soil pH, Nitrogen & SOC: ISRIC SoilGrids REST API
    """
    cache_key = (round(float(lat), 2), round(float(lon), 2))
    cached = _get_cached(_ENV_CACHE, cache_key)
    if cached is not None:
        return cached

    with _get_lock(("env", cache_key)):
        cached = _get_cached(_ENV_CACHE, cache_key)
        if cached is not None:
            return cached

        with ThreadPoolExecutor(max_workers=3) as pool:
            f_weather = pool.submit(_fetch_open_meteo_current, lat, lon)
            f_rain = pool.submit(_fetch_open_meteo_rainfall, lat, lon)
            f_soil = pool.submit(_fetch_soilgrids, lat, lon)

            elevation, temp, humidity, wind_speed, is_water = f_weather.result()
            annual_rainfall, monthly_rainfall = f_rain.result()
            soil_ph, nitrogen, soc = f_soil.result()

        result = {
            "elevation": round(elevation if elevation is not None else 600),
            "annual_rainfall_mm": round(annual_rainfall if annual_rainfall is not None else 1200),
            "monthly_rainfall": monthly_rainfall,
            "soil_ph": round(soil_ph if soil_ph is not None else 6.5, 1),
            "nitrogen": nitrogen if nitrogen is not None else 180,
            "soc": soc if soc is not None else 45,
            "temp": round(temp if temp is not None else 25.0, 1),
            "humidity": round(humidity if humidity is not None else 60),
            "wind_speed": round(wind_speed if wind_speed is not None else 10.0, 1),
            "is_water": is_water
        }
        _set_cached(_ENV_CACHE, cache_key, result)
        return result


def get_live_forecast(lat, lon):
    """
    Fetches 7-day live weather forecast from Open-Meteo API with short caching.
    """
    cache_key = (round(float(lat), 2), round(float(lon), 2))
    cached = _get_cached(_FORECAST_CACHE, cache_key)
    if cached is not None:
        return cached

    url = (
        f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
        f"&current=temperature_2m,relative_humidity_2m,wind_speed_10m,wind_direction_10m"
        f"&daily=temperature_2m_max,temperature_2m_min,precipitation_sum,precipitation_probability_max,et0_fao_evapotranspiration,weathercode&timezone=auto"
    )
    try:
        response = requests.get(url, headers=_HTTP_HEADERS, timeout=5)
        if response.status_code == 200:
            data = response.json()
            _set_cached(_FORECAST_CACHE, cache_key, data)
            return data
    except Exception as e:
        print(f"Live forecast API error: {e}")
    return None