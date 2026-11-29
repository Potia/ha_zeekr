# custom_components/zeekr/vehicle_parser.py

"""
Парсер данных автомобиля - извлечение и форматирование информации
ОБНОВЛЕНО: Правильная интерпретация панорамной крыши (затемняющей шторки)
"""
import logging
from typing import Dict, Any, Optional
from datetime import datetime

import math

# API отдаёт координаты, домноженными на 1e7 * COORD_SCALE (кварк Geely/Zeekr).
# Масштабирование выполняется здесь; потребители получают градусы или None.
COORD_SCALE = 0.36

# Батч «С»: после масштабирования остаётся остаточный сдвиг GCJ-02 (~100-600 м,
# подтверждается практикой openzeekr/zeekr_ev_api). Флаг — чтобы одним переключением
# отключить коррекцию, если свой дамп докажет, что координаты уже WGS-84.
APPLY_GCJ02_CORRECTION = True

_A = 6378245.0
_EE = 0.00669342162296594323


def _out_of_china(lat: float, lon: float) -> bool:
    return not (72.004 <= lon <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def gcj02_to_wgs84(lat: float, lon: float) -> tuple:
    """GCJ-02 -> WGS-84 (стандартный обратный сдвиг в один проход).

    Точность ~1-5 м, вне Китая — без изменений.
    """
    if _out_of_china(lat, lon):
        return lat, lon
    d_lat = _transform_lat(lon - 105.0, lat - 35.0)
    d_lon = _transform_lon(lon - 105.0, lat - 35.0)
    rad_lat = lat / 180.0 * math.pi
    magic = math.sin(rad_lat)
    magic = 1 - _EE * magic * magic
    sqrt_magic = math.sqrt(magic)
    d_lat = (d_lat * 180.0) / ((_A * (1 - _EE)) / (magic * sqrt_magic) * math.pi)
    d_lon = (d_lon * 180.0) / (_A / sqrt_magic * math.cos(rad_lat) * math.pi)
    return lat - d_lat, lon - d_lon

_LOGGER = logging.getLogger(__name__)


def safe_num(value, default=0.0):
    """Численное поле API: ""/null/мусор -> default вместо ValueError."""
    try:
        if value is None or value == '':
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def optional_int(value):
    """Целое из поля API; нет/мусор -> None (сущность unknown, а не 0)."""
    if value is None or value == '':
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


class VehicleDataParser:
    """Парсер для извлечения всей информации о статусе автомобиля"""

    def _calculate_dc_power(self, voltage: float, current: float) -> float:
        """
        Рассчитывает мощность DC зарядки
        Формула: Мощность (кВт) = Напряжение (В) × Ток (А) / 1000
        """
        if voltage and current:
            power_kw = (voltage * abs(current)) / 1000
            return round(power_kw, 1)
        return 0.0

    def _calculate_discharge_power(self, voltage: float, current: float) -> float:
        """Рассчитывает мощность разрядки (V2L, V2H)"""
        if voltage and current:
            power_kw = (voltage * abs(current)) / 1000
            return round(power_kw, 1)
        return 0.0

    def _parse_dc_charge_status(self, status_code: str) -> str:
        """Парсит статус DC зарядки"""
        status_map = {
            '0': 'Не активна',
            '1': 'Подключена',
            '2': 'Идёт зарядка',
            '3': 'Завершена',
            '4': 'Приостановлена',
        }
        return status_map.get(str(status_code), f'Неизвестно ({status_code})')

    def _parse_dc_dc_status(self, status_code: str) -> str:
        """Парсит статус DC/DC конвертера (преобразует 400В в 12В)"""
        status_map = {
            '0': 'Отключен',
            '1': 'Переход',
            '2': 'Ошибка',
            '3': 'Активен',
        }
        return status_map.get(str(status_code), f'Неизвестно ({status_code})')

    def _parse_charger_state(self, state_code: str) -> str:
        """Извлекаем состояние зарядного устройства с комплексным анализом"""

        # Получаем данные о зарядке для проверки контекста
        ev_status = self.data.get('additionalVehicleStatus', {}).get('electricVehicleStatus', {})

        # 1. Проверяем общий статус зарядки (chargeSts)
        charge_sts = ev_status.get('chargeSts', '0')
        if str(charge_sts) == '3':
            return "Зарядка завершена"

        # 2. Если код состояния '3' (обычно DC), проверяем, не закончилась ли она
        if str(state_code) == '3':
            dc_sts = ev_status.get('dcChargeSts', '0')
            time_to_charge = int(safe_num(ev_status.get('timeToFullyCharged'), 2047))
            if str(dc_sts) != '2' and time_to_charge == 0:
                return "Зарядка завершена"

        # Ross98 (老款 001, дамп): 0=свободно, 1=ожидание, 2=AC идёт,
        # 4=AC остановлена, 15=DC рабочая, 24=DC идёт, 25/26=остановлена
        state_map = {
            '0': 'Не подключено',
            '1': 'Подключено, ожидание',
            '2': 'Зарядка AC',
            '4': 'Зарядка AC остановлена',
            '15': 'Зарядка DC',
            '24': 'Зарядка DC идёт',
            '25': 'Зарядка остановлена',
            '26': 'Зарядка остановлена',
        }

        return state_map.get(str(state_code), f"Неизвестно ({state_code})")
    def __init__(self, raw_data: Dict[str, Any]):
        """Инициализация парсера"""
        self.data = raw_data

    # ==================== БАЗОВАЯ ИНФОРМАЦИЯ ====================

    def get_vin(self) -> str:
        """Получает VIN номер автомобиля"""
        return self.data.get('configuration', {}).get('vin', 'N/A')

    def get_engine_status(self) -> str:
        """Получает статус двигателя"""
        status = self.data.get('basicVehicleStatus', {}).get('engineStatus', 'unknown')
        return 'Работает' if status == 'engine_running' else 'Выключен'

    def get_last_update_time(self) -> str:
        """Получает время последнего обновления"""
        timestamp = int(self.data.get('updateTime', 0))
        if timestamp:
            dt = datetime.fromtimestamp(timestamp / 1000)
            return dt.strftime('%Y-%m-%d %H:%M:%S')
        return 'N/A'

    def get_theft_and_security_status(self) -> Dict[str, Any]:
        """Получает информацию об охране и защите от кражи"""
        theft = self.data.get('theftNotification', {})
        eg = self.data.get('eg', {}).get('blocked', {})

        activated = int(theft.get('activated', 0))

        status_map = {
            0: 'Отключена',
            1: 'Активируется',
            2: 'Поставлена на охрану',
            3: 'Активна',
        }

        return {
            'theft_protection': status_map.get(activated, 'Неизвестно'),
            'theft_activated': activated == 3,
            'engine_locked': bool(int(eg.get('status', 0))),
            'activation_time': int(theft.get('time', 0)),
        }

    # ==================== БАТАРЕЯ И ЗАРЯД ====================

    def get_battery_info(self) -> Dict[str, Any]:
        """Получает информацию о батарее"""
        ev_status = self.data.get('additionalVehicleStatus', {}).get('electricVehicleStatus', {})
        main_battery = self.data.get('additionalVehicleStatus', {}).get('maintenanceStatus', {}).get(
            'mainBatteryStatus', {})

        return {
            # 🎯 ОСНОВНАЯ БАТАРЕЯ (%)
            'battery_percentage': int(safe_num(ev_status.get('chargeLevel'), 0)),
            'distance_to_empty': int(safe_num(ev_status.get('distanceToEmptyOnBatteryOnly'), 0)),
            'charge_status': self._parse_charge_status(ev_status.get('chargeSts', '0')),
            'avg_power_consumption': float(safe_num(ev_status.get('averPowerConsumption'), 0)),
            'time_to_fully_charged': self._parse_time_to_charge(ev_status.get('timeToFullyCharged')),

            # 🎯 12V БАТАРЕЯ (вспомогательная)
            'aux_battery_percentage': float(safe_num(main_battery.get('chargeLevel'), 0)),
            'aux_battery_voltage': float(safe_num(main_battery.get('voltage'), 0)),

            # Неизвестные параметры
            'soc': float(safe_num(ev_status.get('stateOfCharge'), 0)),
            'soh': float(safe_num(ev_status.get('stateOfHealth'), 0)),

            # Температура батареи
            'hv_temp_level': self._parse_hv_temp_level(ev_status.get('hvTempLevel', '0')),
            'hv_temp_level_numeric': int(safe_num(ev_status.get('hvTempLevel'), 0)),
        }
    def _parse_hv_temp_level(self, level_code: str) -> str:
        """Переводит уровень температуры батареи"""
        temp_map = {
            '0': 'Тёплая',
            '1': 'Прохладная',
            '2': 'Холодная',
            '3': 'Очень холодная',
        }
        return temp_map.get(str(level_code), 'Неизвестно')

    def _parse_charge_status(self, status_code: str) -> str:
        """Переводит код статуса заряда на русский"""
        status_map = {
            '0': 'Не подключено',
            '1': 'Подключено (ожидание)',
            '2': 'Предзарядка',
            '3': 'Зарядка завершена',
            '4': 'Зарядка завершена',
            '5': 'Приостановлено',
        }
        return status_map.get(str(status_code), 'Неизвестно')

    def get_ac_charging_info(self) -> Dict[str, Any]:
        """Получить информацию о медленной зарядке"""
        ev_status = self.data.get('additionalVehicleStatus', {}).get('electricVehicleStatus', {})

        # chargeUAct - Напряжение (V), chargeIAct - Ток (A)
        voltage = float(ev_status.get('chargeUAct', 0))
        current = float(ev_status.get('chargeIAct', 0))

        return {
            'ac_voltage': voltage,
            'ac_current': current,
            # Можно добавить статус зарядки, если нужно: ev_status.get('chargeSts')
        }
    # ==================== ТЕМПЕРАТУРА ====================

    def get_temperature_info(self) -> Dict[str, Any]:
        """Получает информацию о температуре"""
        climate = self.data.get('additionalVehicleStatus', {}).get('climateStatus', {})

        return {
            'interior_temp': float(climate.get('interiorTemp', 0)),
            'exterior_temp': float(climate.get('exteriorTemp', 0)),
            'cabin_temp_reduction_status': bool(climate.get('cabinTempReductionStatus', 0)),
            'climate_over_heat_proactive': bool(climate.get('climateOverHeatProActive', 'false') == 'true'),
        }

    # ==================== ПОЛОЖЕНИЕ И КООРДИНАТЫ ====================

    def get_position_info(self) -> Dict[str, Any]:
        """Получает информацию о положении автомобиля"""
        position = self.data.get('basicVehicleStatus', {}).get('position', {})

        latitude_raw = position.get('latitude', '')
        longitude_raw = position.get('longitude', '')

        # К5: нет координат — None (unknown), а не 0.0 (Null Island)
        latitude = None
        longitude = None
        if latitude_raw and longitude_raw:
            try:
                latitude = int(latitude_raw) / 1e7 / COORD_SCALE
                longitude = int(longitude_raw) / 1e7 / COORD_SCALE
                if APPLY_GCJ02_CORRECTION and latitude is not None and longitude is not None:
                    latitude, longitude = gcj02_to_wgs84(latitude, longitude)
            except (TypeError, ValueError):
                latitude = None
                longitude = None

        return {
            'latitude': latitude,
            'longitude': longitude,
            'altitude': int(position.get('altitude', 0)) if position.get('altitude') else 0,
            'direction': int(position.get('direction', 0)) if position.get('direction') else 0,
            'can_be_trusted': bool(position.get('posCanBeTrusted', 'false') == 'true'),
        }

    def get_gps_status(self) -> Dict[str, Any]:
        """Получает статус GPS"""
        position = self.data.get('basicVehicleStatus', {}).get('position', {})

        has_gps = bool(position.get('latitude') and position.get('longitude'))

        return {
            'has_gps_signal': has_gps,
            'gps_status': 'GPS активен' if has_gps else 'GPS потерян',
            'coordinates_trusted': position.get('posCanBeTrusted') == 'true',
            'location_upload_enabled': position.get('carLocatorStatUploadEn') == 'true',
            'latitude': float(position['latitude']) / 1e7 / COORD_SCALE if position.get('latitude') else None,
            'longitude': float(position['longitude']) / 1e7 / COORD_SCALE if position.get('longitude') else None,
            'altitude': int(position.get('altitude', 0)) if position.get('altitude') else None,
        }

    # ==================== ДВЕРИ И БЕЗОПАСНОСТЬ ====================

    def get_security_info(self) -> Dict[str, Any]:
        """Получает информацию о безопасности"""
        safety = self.data.get('additionalVehicleStatus', {}).get('drivingSafetyStatus', {})

        return {
            'driver_door_open': bool(int(safety.get('doorOpenStatusDriver', 0))),
            'passenger_door_open': bool(int(safety.get('doorOpenStatusPassenger', 0))),
            'driver_rear_door_open': bool(int(safety.get('doorOpenStatusDriverRear', 0))),
            'passenger_rear_door_open': bool(int(safety.get('doorOpenStatusPassengerRear', 0))),
            'trunk_open': bool(int(safety.get('trunkOpenStatus', 0))),
            'engine_hood_open': bool(int(safety.get('engineHoodOpenStatus', 0))),
            'central_lock': self._parse_central_lock(safety.get('centralLockingStatus')),
            'driver_lock': self._parse_lock_status(safety.get('doorLockStatusDriver', '0')),
            'passenger_lock': self._parse_lock_status(safety.get('doorLockStatusPassenger', '0')),
            'driver_rear_lock': self._parse_lock_status(safety.get('doorLockStatusDriverRear', '0')),
            'passenger_rear_lock': self._parse_lock_status(safety.get('doorLockStatusPassengerRear', '0')),
            'trunk_lock': self._parse_lock_status(safety.get('trunkLockStatus', '0')),
            'electric_park_brake': self._parse_park_brake(safety.get('electricParkBrakeStatus', '0')),
            'srs_crash_status': bool(int(safety.get('srsCrashStatus', 0))),
            'alarm_status': safety.get('vehicleAlarm', {}).get('alrmSt', '0'),
        }

    def _parse_lock_status(self, lock_code: str) -> str:
        """Извлекаем статус блокировки"""
        lock_map = {
            '0': 'Неизвестно',
            '1': 'Заблокировано',
            '2': 'Разблокировано',
        }
        return lock_map.get(str(lock_code), 'Неизвестно')

    def _parse_central_lock(self, lock_code):
        """Центральный замок. Ross98 (老款 001): 0=не заблокировано,
        1=разблокировано, 2=заблокировано."""
        if lock_code is None or lock_code == '':
            return None
        lock_map = {
            '0': 'Не заблокировано',
            '1': 'Разблокировано',
            '2': 'Заблокировано',
        }
        return lock_map.get(str(lock_code), f'Неизвестно ({lock_code})')
    def _parse_park_brake(self, status_code: str) -> str:
        """Переводит статус электронного тормоза парковки"""
        status_map = {
            '0': 'Выключено',
            '1': 'Включено',
            '2': 'Ошибка',
        }
        return status_map.get(str(status_code), 'Неизвестно')

    # ==================== ОКНА ====================

    def get_windows_info(self) -> Dict[str, Any]:
        """Получает информацию об окнах"""
        climate = self.data.get('additionalVehicleStatus', {}).get('climateStatus', {})

        return {
            'driver_window': self._parse_window_status(climate.get('winStatusDriver', '2')),
            'passenger_window': self._parse_window_status(climate.get('winStatusPassenger', '2')),
            'driver_rear_window': self._parse_window_status(climate.get('winStatusDriverRear', '2')),
            'passenger_rear_window': self._parse_window_status(climate.get('winStatusPassengerRear', '2')),
            'driver_window_pos': self._parse_window_pos(climate.get('winPosDriver')),
            'passenger_window_pos': self._parse_window_pos(climate.get('winPosPassenger')),
            'driver_rear_window_pos': self._parse_window_pos(climate.get('winPosDriverRear')),
            'passenger_rear_window_pos': self._parse_window_pos(climate.get('winPosPassengerRear')),
            'window_close_reminder': self._parse_window_reminder(climate.get('winCloseReminder', '0')),
            'defrost': bool(climate.get('defrost', 'false') == 'true'),
        }
    def _parse_window_status(self, status_code: str) -> str:
        """Переводит код статуса окна.

        Ross98 + RexzeLu + Fryyyyy (независимо): 1=open, 2=closed,
        0=полностью закрыт (0%).
        """
        if status_code is None or status_code == '':
            return None
        status_map = {
            '0': 'Закрыто',
            '1': 'Открыто',
            '2': 'Закрыто',
        }
        return status_map.get(str(status_code), 'Неизвестно')

    def _parse_window_pos(self, raw):
        """Степень открытия 0-100% (winPos/sunroofPos); нет/мусор/101 -> None.

        RexzeLu: 101 у sunroofPos/curtainPos = «нет детали», а не 101%.
        """
        val = optional_int(raw)
        if val is None or val == 101 or not (0 <= val <= 100):
            return None
        return val

    def _parse_time_to_charge(self, raw):
        """Минут до зарядки. Fryyyyy: 2046 = оценка не готова, 2047 = не будет;
        <=0 или >=2046 -> None (нет оценки), а не «2047 минут»."""
        val = optional_int(raw)
        if val is None or val <= 0 or val >= 2046:
            return None
        return val
    def _parse_window_reminder(self, code: str) -> str:
        """Парсит напоминание о закрытии окна"""
        map_reminder = {
            '0': 'Нет напоминания',
            '1': 'Окна приоткрыты',
            '2': 'Окна открыты',
            '3': 'Нужно закрыть окна',
        }
        return map_reminder.get(str(code), 'Неизвестно')

    # ==================== ПАНОРАМНАЯ КРЫША (ПОЛНОСТЬЮ ИСПРАВЛЕНО) ====================

    def get_panorama_transparency(self):
        """Прозрачность панорамной крыши, % (электрохромная панорама).

        Заменяет сгоревшую логику «шторок»: у 老款 001 шторок нет,
        sunroofPos = степень прозрачности; 101 = «нет детали» -> unknown.
        """
        climate = self.data.get('additionalVehicleStatus', {}).get('climateStatus', {})
        return self._parse_window_pos(climate.get('sunroofPos'))
    def get_climate_info(self) -> Dict[str, Any]:
        """Получает информацию о климате"""
        climate = self.data.get('additionalVehicleStatus', {}).get('climateStatus', {})

        return {
            'interior_temp': float(safe_num(climate.get('interiorTemp'), 0)),
            'exterior_temp': float(safe_num(climate.get('exteriorTemp'), 0)),
            # Sts = вкл/выкл. Ross98 + Fryyyyy (независимо): 1=вкл, 2=выкл, 0=не задействовано.
            # Поле водителя встречается в двух написаниях — пробуем оба.
            'steering_wheel_heating': self._parse_heating_status(climate.get('steerWhlHeatingSts')),
            'driver_heating': self._parse_heating_status(
                climate.get('drvHeatingSts', climate.get('drvHeatSts'))),
            'passenger_heating': self._parse_heating_status(climate.get('passHeatingSts')),
            # Уровень — ТОЛЬКО в *HeatingDetail; поля нет в дампе -> unknown,
            # а не выдуманный «Уровень 2» при заглушённой машине.
            # Ross98: Detail СОХРАНЯЕТ последнее значение после выключения обогрева —
            # поэтому уровень показываем, только когда Sts = 1 (вкл); иначе unknown.
            'driver_heating_level': self._parse_heating_level(
                climate.get('drvHeatingDetail'),
                climate.get('drvHeatingSts', climate.get('drvHeatSts'))),
            'passenger_heating_level': self._parse_heating_level(
                climate.get('passHeatingDetail'),
                climate.get('passHeatingSts')),

            # === ВЕНТИЛЯЦИЯ ===
            'air_blower_active': climate.get('airBlowerActive', 'false') == 'true',
            'defrost': climate.get('defrost', 'false') == 'true',
        }
    def _parse_heating_status(self, status_code: str) -> str:
        """Статус обогрева (*HeatingSts): 1=вкл, 2=выкл, 0=не задействовано."""
        if status_code is None or status_code == '':
            return None
        status_map = {
            '0': 'Не задействован',
            '1': 'Включен',
            '2': 'Выключен',
        }
        return status_map.get(str(status_code), f'Неизвестно ({status_code})')

    def _parse_heating_level(self, level_code, sts_code=None):
        """Уровень обогрева (*HeatingDetail): 0=выкл, 1=низкий, 2=средний, 3=высокий.

        Гейт по *HeatingSts: Detail переживает выключение (последний уровень
        залипает), поэтому при Sts != 1 («вкл») уровень — unknown.
        """
        if level_code is None or level_code == '':
            return None
        if sts_code is None or str(sts_code) != '1':
            return None
        level_map = {
            '0': 'Выключен',
            '1': 'Низкий',
            '2': 'Средний',
            '3': 'Высокий',
        }
        return level_map.get(str(level_code), f'Неизвестно ({level_code})')
    def get_tires_info(self) -> Dict[str, Any]:
        """Получает информацию о давлении в шинах"""
        maintenance = self.data.get('additionalVehicleStatus', {}).get('maintenanceStatus', {})

        return {
            'driver_tire': float(maintenance.get('tyreStatusDriver', 0)),
            'passenger_tire': float(maintenance.get('tyreStatusPassenger', 0)),
            'driver_rear_tire': float(maintenance.get('tyreStatusDriverRear', 0)),
            'passenger_rear_tire': float(maintenance.get('tyreStatusPassengerRear', 0)),
            'driver_temp': float(maintenance.get('tyreTempDriver', 0)),
            'passenger_temp': float(maintenance.get('tyreTempPassenger', 0)),
            'driver_rear_temp': float(maintenance.get('tyreTempDriverRear', 0)),
            'passenger_rear_temp': float(maintenance.get('tyreTempPassengerRear', 0)),
        }

    # ==================== ОДОМЕТР И ТО ====================

    def get_maintenance_info(self) -> Dict[str, Any]:
        """Получает информацию о техническом обслуживании"""
        maintenance = self.data.get('additionalVehicleStatus', {}).get('maintenanceStatus', {})

        return {
            'odometer': float(maintenance.get('odometer', 0)),
            'days_to_service': int(safe_num(maintenance.get('daysToService'), 0)),
            'distance_to_service': int(safe_num(maintenance.get('distanceToService'), 0)),
            'service_warning_status': bool(int(maintenance.get('serviceWarningStatus', 0))),
            'brake_fluid_level': self._parse_fluid_level(maintenance.get('brakeFluidLevelStatus')),
            'washer_fluid_level': self._parse_washer_fluid_level(maintenance.get('washerFluidLevelStatus')),
            'engine_coolant_level': self._parse_fluid_level(maintenance.get('engineCoolantLevelStatus')),
        }

    def _parse_fluid_level(self, level_code) -> Optional[str]:
        """Уровень жидкости (тормозной/охлаждающей).

        Конвенция Geely (проверено живыми данными и соседним полем washerFluid):
        0 = норма (Lynk&Co runningStatus-дамп, наш кулент 29.11 при отсутствии
        предупреждений на приборке); 3 = не мониторится / нет данных (Smart #1 EV
        отдаёт 3 всегда; у Ross98 на 老款 001 оба поля = константа 3).
        1/2 ни одним источником не декодированы — отдаём код как есть.
        """
        if level_code is None or level_code == '':
            return None
        level_map = {
            '0': 'Норма',
            '3': 'Нет данных',
        }
        return level_map.get(str(level_code), f'Неизвестно ({level_code})')
    def _parse_washer_fluid_level(self, level_code) -> Optional[str]:
        """
        Парсит уровень жидкости омывателя
        (может быть инверсная логика у Zeekr)
        """
        if level_code is None or level_code == '':
            return None
        level_map = {
            '0': 'Полный',
            '1': 'Низкий',
        }
        return level_map.get(str(level_code), f'Неизвестно ({level_code})')

    # ==================== СКОРОСТЬ И ДВИЖЕНИЕ ====================

    def get_movement_info(self) -> Dict[str, Any]:
        """Получает информацию о движении"""
        basic = self.data.get('basicVehicleStatus', {})
        running = self.data.get('additionalVehicleStatus', {}).get('runningStatus', {})
        driving = self.data.get('additionalVehicleStatus', {}).get('drivingBehaviourStatus', {})

        return {
            # ===== СКОРОСТЬ =====
            'speed': float(safe_num(basic.get('speed'), 0)),
            'speed_valid': self._parse_speed_validity(basic.get('speedValidity', 'false')),
            'avg_speed': int(safe_num(running.get('avgSpeed'), 0)),
            'speed_numeric': float(safe_num(basic.get('speed'), 0)),

            # ===== КОРОБКА ПЕРЕДАЧ =====
            'gear_auto': self._parse_gear_status(driving.get('gearAutoStatus')),
            'gear_auto_numeric': int(safe_num(driving.get('gearAutoStatus'), 0)),
            'engine_rpm': float(safe_num(driving.get('engineSpeed'), 0)),

            # ===== ДВИГАТЕЛЬ =====
            'engine_status': 'engine_running' if basic.get('engineStatus') == 'engine_running' else 'engine_off',

            # ===== НАПРАВЛЕНИЕ =====
            'direction': int(safe_num(basic.get('direction'), 0)),

            # ===== ОДОМЕТРЫ =====
            'trip_meter_1': float(safe_num(running.get('tripMeter1'), 0)),
            'trip_meter_2': float(safe_num(running.get('tripMeter2'), 0)),

            # ===== ОГНИ =====
            'drl_active': bool(int(safe_num(running.get('drl'), 0))),
            'hi_beam_active': bool(int(safe_num(running.get('hiBeam'), 0))),
            'lo_beam_active': bool(int(safe_num(running.get('loBeam'), 0))),
        }
    def _parse_speed_validity(self, validity: str) -> str:
        """Парсит достоверность скорости"""
        return 'Достоверна' if validity == 'true' else 'Недостоверна'

    def _parse_gear_status(self, gear_code: str) -> str:
        """Передача (gearAutoStatus). Ross98 (老款 001): 0=P, 1=R, 2=N, 3=D."""
        if gear_code is None or gear_code == '':
            return None
        gear_map = {
            '0': 'P',
            '1': 'R',
            '2': 'N',
            '3': 'D',
        }
        return gear_map.get(str(gear_code), f'Неизвестно ({gear_code})')
    def get_brake_status(self) -> Dict[str, Any]:
        """Получает информацию о тормозах"""
        running = self.data.get('additionalVehicleStatus', {}).get('runningStatus', {})

        stop_lights = bool(int(running.get('stopLi', 0)))

        return {
            'is_braking': stop_lights,
            'brake_status': self._parse_stop_light_status(running.get('stopLi', '0')),
            'stop_lights_on': stop_lights,
        }

    def _parse_stop_light_status(self, status: str) -> str:
        """Парсит статус стоп-сигналов"""
        status_map = {
            '0': 'Выключены',
            '1': 'Тормозит',
        }
        return status_map.get(str(status), 'Неизвестно')

    # ==================== ОГНИ ====================

    def get_lights_status(self) -> Dict[str, Any]:
        """Получает полный статус всех огней"""
        running = self.data.get('additionalVehicleStatus', {}).get('runningStatus', {})

        return {
            'drl_active': bool(int(running.get('drl', 0))),
            'hi_beam': bool(int(running.get('hiBeam', 0))),
            'lo_beam': bool(int(running.get('loBeam', 0))),
            'front_fog': bool(int(running.get('frntFog', 0))),
            'rear_fog': bool(int(running.get('reFog', 0))),
            'stop_lights': bool(int(running.get('stopLi', 0))),
            'reverse_lights': bool(int(running.get('reverseLi', 0))),
            'corner_lights': bool(int(running.get('cornrgLi', 0))),

            'lights_status': self._get_lights_summary(running),
            'is_night_mode': not bool(int(running.get('drl', 0))) and not bool(int(running.get('hiBeam', 0))),
        }

    def _get_lights_summary(self, running: Dict) -> str:
        """Возвращает текстовое описание огней"""
        drl = bool(int(running.get('drl', 0)))
        lo_beam = bool(int(running.get('loBeam', 0)))
        hi_beam = bool(int(running.get('hiBeam', 0)))
        stop = bool(int(running.get('stopLi', 0)))

        if stop:
            return 'Тормозит'
        elif hi_beam:
            return 'Дальний свет'
        elif lo_beam:
            return 'Ближний свет'
        elif drl:
            return 'Дневные огни'
        else:
            return 'Огни выключены'

    # ==================== ЗАГРЯЗНЕНИЕ ====================

    def get_pollution_info(self) -> Dict[str, Any]:
        """Получает информацию о качестве воздуха"""
        pollution = self.data.get('additionalVehicleStatus', {}).get('pollutionStatus', {})

        return {
            'interior_pm25': optional_int(pollution.get('interiorPM25')),
            'interior_pm25_level': self._parse_pm25_level(pollution.get('interiorPM25Level')),
            'exterior_pm25': optional_int(pollution.get('exteriorPM25')),
            'exterior_pm25_level': self._parse_pm25_level(pollution.get('exteriorPM25Level')),
            'relative_humidity': optional_int(pollution.get('relHumSts')),
        }
    def _parse_pm25_level(self, level_code) -> str:
        """Уровень PM2.5. Ross98 (老款 001): 0=отличный, 1=хороший, 2=лёгкое,
        3=среднее, 4=тяжёлое загрязнение."""
        if level_code is None or level_code == '':
            return None
        level_map = {
            '0': 'Отличный',
            '1': 'Хороший',
            '2': 'Лёгкое загрязнение',
            '3': 'Среднее загрязнение',
            '4': 'Тяжёлое загрязнение',
        }
        return level_map.get(str(level_code), f'Неизвестно ({level_code})')
    def get_air_quality_alert(self) -> Dict[str, Any]:
        """Проверяет качество воздуха (ВНИМАНИЕ!)"""
        pollution = self.data.get('additionalVehicleStatus', {}).get('pollutionStatus', {})

        interior_pm25 = int(safe_num(pollution.get('interiorPM25'), 0))
        interior_level = int(safe_num(pollution.get('interiorPM25Level'), 0))
        humidity = int(safe_num(pollution.get('relHumSts'), 0))

        alerts = []

        if interior_pm25 > 300:
            alerts.append(f"Критическое загрязнение: PM2.5 = {interior_pm25} мкг/м³ (норма < 35)")
        elif interior_pm25 > 100:
            alerts.append(f"Очень плохое качество воздуха: PM2.5 = {interior_pm25} мкг/м³")

        # Шкала Ross98: 4 = тяжёлое загрязнение (максимум)
        if interior_level >= 4:
            alerts.append("Уровень загрязнения: тяжёлый")

        if humidity > 100:
            alerts.append(f"Ошибка датчика влажности: {humidity}%")

        return {
            'alerts': alerts,
            'interior_pm25': interior_pm25,
            'interior_level': interior_level,
            'humidity': humidity,
            'has_alerts': len(alerts) > 0,
        }
    def get_park_info(self) -> Dict[str, Any]:
        """
        Получает информацию о парковке

        ✅ ЗАЩИТА ОТ ПУСТЫХ СТРОК!
        """

        # Шаг 1: Получаем значение как строку
        park_time_str = self.data.get('parkTime', {}).get('status', '')

        # Шаг 2: Проверяем, пуста ли строка
        if not park_time_str or park_time_str == '':
            _LOGGER.debug("parkTime пуста — машина не припаркована")
            return {
                'is_parked': False,
                'parked_since': None,
                'park_duration': 'Не припаркован',
                'total_seconds': 0,
            }
        try:
            park_time_ms = int(park_time_str)
        except (ValueError, TypeError) as e:
            _LOGGER.warning("Не могу преобразовать parkTime в число: %s — %s", park_time_str, e)
            return {
                'is_parked': False,
                'parked_since': None,
                'park_duration': 'Не припаркован',
                'total_seconds': 0,
            }

            # Шаг 4: Если время = 0, не припаркована
        if park_time_ms == 0:
            return {
                'is_parked': False,
                'parked_since': None,
                'park_duration': 'Не припаркован',
                'total_seconds': 0,
            }

            # Шаг 5: Рассчитываем время парковки
        try:
            park_datetime = datetime.fromtimestamp(park_time_ms / 1000)
            current_time = datetime.now()
            park_duration = current_time - park_datetime

            total_seconds = int(park_duration.total_seconds())
            days = total_seconds // 86400
            hours = (total_seconds % 86400) // 3600
            minutes = (total_seconds % 3600) // 60

            # Форматируем красивый вывод
            if days > 0:
                duration_str = f"{days}д {hours}ч {minutes}м"
            elif hours > 0:
                duration_str = f"{hours}ч {minutes}м"
            else:
                duration_str = f"{minutes}м"

            _LOGGER.debug("Припаркована %s", duration_str)

            return {
                'is_parked': True,
                'parked_since': park_datetime.strftime('%Y-%m-%d %H:%M:%S'),
                'park_duration': duration_str,
                'total_seconds': total_seconds,
            }
        except Exception as e:
            _LOGGER.warning("Ошибка при расчёте времени парковки: %s", e)
            return {
                'is_parked': False,
                'parked_since': None,
                'park_duration': 'Ошибка данных',
                'total_seconds': 0,
            }

    # ==================== ЗАРЯДКА ====================

    def get_charging_info(self) -> Dict[str, Any]:
        """Получает информацию о зарядке (AC и DC)"""
        ev_status = self.data.get('additionalVehicleStatus', {}).get('electricVehicleStatus', {})

        u_act = float(safe_num(ev_status.get('dcChargePileUAct'), 0))
        i_act = float(safe_num(ev_status.get('dcChargePileIAct'), 0))
        dis_u = float(safe_num(ev_status.get('disChargeUAct'), 0))
        dis_i = float(safe_num(ev_status.get('disChargeIAct'), 0))

        return {
            # ===== AC ЗАРЯДКА =====
            'charge_status': self._parse_charge_status(ev_status.get('chargeSts', '0')),
            'charge_pile_voltage': u_act,
            'current_power_input': float(safe_num(ev_status.get('averPowerConsumption'), 0)),
            'ac_charge_status': self._parse_charge_status(ev_status.get('chargeSts', '0')),

            # ===== DC ЗАРЯДКА (БЫСТРАЯ) =====
            'dc_charge_status': self._parse_dc_charge_status(ev_status.get('dcChargeSts', '0')),
            'dc_charge_pile_current': i_act,
            'dc_charge_pile_voltage': u_act,
            'dc_power': self._calculate_dc_power(u_act, i_act),
            'dc_dc_activated': bool(int(safe_num(ev_status.get('dcDcActvd'), 0))),
            'dc_dc_connect_status': self._parse_dc_dc_status(ev_status.get('dcDcConnectStatus', '0')),

            # ===== РАЗРЯДКА (V2L, V2H) =====
            'discharge_voltage': dis_u,
            'discharge_current': dis_i,
            'discharge_power': self._calculate_discharge_power(dis_u, dis_i),
            'discharge_connector_status': self._parse_charge_connector_status(
                ev_status.get('disChargeConnectStatus', '0')),

            # ===== ОБЩАЯ ИНФОРМАЦИЯ =====
            'charger_state': self._parse_charger_state(ev_status.get('chargerState', '0')),
            'time_to_fully_charged': self._parse_time_to_charge(ev_status.get('timeToFullyCharged')),
        }
    def _parse_charge_connector_status(self, status_code: str) -> str:
        """Парсит статус разъема зарядки"""
        status_map = {
            '0': 'Не подключен',
            '1': 'Подключен',
            '2': 'Ошибка',
        }
        return status_map.get(str(status_code), 'Неизвестно')

    def estimate_battery_recovery(self) -> Dict[str, Any]:
        """
        Оценивает восстановление батареи через рекуперативное торможение
        """
        running = self.data.get('additionalVehicleStatus', {}).get('runningStatus', {})
        basic = self.data.get('basicVehicleStatus', {})
        ev_status = self.data.get('additionalVehicleStatus', {}).get('electricVehicleStatus', {})

        is_braking = bool(int(running.get('stopLi', 0)))
        speed = float(basic.get('speed', 0))
        charge_level = int(ev_status.get('chargeLevel', 0))

        return {
            'is_braking': is_braking,
            'speed': speed,
            'current_charge': charge_level,
            'is_recovering': is_braking and speed > 0,
            'recovery_status': 'Рекуперация' if (is_braking and speed > 0) else 'Нет восстановления',
        }

    def get_ahbc_status(self) -> str:
        """
        Получает статус AHBC с отладкой.
        JSON путь: additionalVehicleStatus -> runningStatus -> ahbc
        """
        # 1. Пробуем получить additionalVehicleStatus
        additional = self.data.get('additionalVehicleStatus')

        # Если вдруг данные обернуты еще раз в 'data' (бывает при сохранении файлов)
        if not additional:
            additional = self.data.get('data', {}).get('additionalVehicleStatus')

        if not additional:
            return None

        # 2. Пробуем получить runningStatus
        running = additional.get('runningStatus')
        if not running:
            return None

        # 3. Ищем значение ahbc
        ahbc_val = running.get('ahbc')

        # Если ключа нет совсем
        if ahbc_val is None:
            return None

        # 4. Преобразуем в строку и проверяем
        val_str = str(ahbc_val).strip()

        if val_str == '0':
            return "Выключен"  # 0 = off
        elif val_str == '1':
            return "Включен"   # 1 = on

        # Если пришло что-то странное (не 0 и не 1), покажем это
        return f"Неизвестно ({val_str})"