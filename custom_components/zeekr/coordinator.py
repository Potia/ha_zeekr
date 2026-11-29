# custom_components/zeekr/coordinator.py
"""Data Coordinator для Zeekr интеграции"""

import hashlib
import json
import logging
import os
from datetime import timedelta, datetime
from typing import Dict, Any, Optional

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN, DEFAULT_SCAN_INTERVAL
from .zeekr_api import ZeekrAuthError

_LOGGER = logging.getLogger(__name__)

# Батч «В»: машина засыпает через ~15 минут покоя; опрос статуса её не будит,
# но долбить API каждые 60 с, когда данные не меняются, незачем.
STALE_POLLS = 3      # сколько подряд одинаковых ответов считаем «машина спит»
SLEEP_INTERVAL = 900 # интервал для спящей машины, секунд
DUMP_KEEP = 50       # сколько дампов API хранить в zeekr_responses/


class ZeekrDataCoordinator(DataUpdateCoordinator):
    """Class to manage fetching Zeekr data from API"""

    def __init__(
        self,
        hass: HomeAssistant,
        api_client,
        responses_dir: Optional[str] = None,
        config_entry: Optional[ConfigEntry] = None,
    ):
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )

        self.api_client = api_client
        self.responses_dir = responses_dir
        self.last_response = None  # Сохраняем последний ответ
        self._fingerprint: Optional[str] = None
        self._stale_polls = 0

    # ---------- батч «В»: адаптивный интервал ----------

    @staticmethod
    def _fingerprint_of(data: Dict[str, Any]) -> Optional[str]:
        try:
            return hashlib.md5(
                json.dumps(data, sort_keys=True, default=str).encode('utf-8')
            ).hexdigest()
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _is_charging(data: Dict[str, Any]) -> bool:
        for status in data.values():
            ev = (status.get('additionalVehicleStatus') or {}).get('electricVehicleStatus') or {}
            if str(ev.get('chargeSts', '0')) in ('1', '2'):
                return True
        return False

    def _apply_interval(self, data: Dict[str, Any]) -> None:
        """Данные меняются (машина бодрствует) или зарядка — базовый интервал.
        Несколько подряд одинаковых ответов — машина спит, редем интервал."""
        fp = self._fingerprint_of(data)
        if fp is not None and fp == self._fingerprint:
            self._stale_polls += 1
        else:
            self._stale_polls = 0
        self._fingerprint = fp

        if self._is_charging(data) or self._stale_polls < STALE_POLLS:
            interval = DEFAULT_SCAN_INTERVAL
        else:
            interval = SLEEP_INTERVAL

        new_interval = timedelta(seconds=interval)
        if self.update_interval != new_interval:
            self.update_interval = new_interval
            _LOGGER.debug(
                "Интервал опроса Zeekr: %s с (одинаковых ответов подряд: %s)",
                interval, self._stale_polls,
            )

    # ---------- опрос ----------

    async def _async_update_data(self) -> Dict[str, Any]:
        """Fetch data from Zeekr API."""
        try:
            _LOGGER.debug("Fetching Zeekr vehicle data")

            # Получаем список автомобилей
            success, vehicles = await self.hass.async_add_executor_job(
                self.api_client.get_vehicles
            )

            if not success:
                raise UpdateFailed("Failed to fetch vehicle list")

            # Батч «В»: пустой VIN рождал мёртвые сущности вида zeekr__battery
            vehicles = [vin for vin in (vehicles or []) if vin]

            # Для каждого автомобиля получаем статус
            vehicles_data = {}
            for vin in vehicles:
                success, status = await self.hass.async_add_executor_job(
                    self.api_client.get_vehicle_status, vin
                )

                if success and status:
                    vehicles_data[vin] = status
                    self.last_response = status

                    # К4: дамп вне www; батч «В»: с ротацией (DUMP_KEEP файлов)
                    await self._async_save_response_to_file(vin, status)
                else:
                    _LOGGER.warning("Failed to fetch status for %s", vin)

            if not vehicles_data:
                raise UpdateFailed("No vehicle data received")

            self._apply_interval(vehicles_data)

            _LOGGER.debug("Successfully fetched data for %s vehicles", len(vehicles_data))
            return vehicles_data

        except ZeekrAuthError as err:
            # Батч «В»: протухшие токены -> reauth-поток в UI, а не вечный retry
            raise ConfigEntryAuthFailed(
                f"Zeekr отклонил учётные данные ({err}). Требуется повторная авторизация."
            ) from err
        except UpdateFailed:
            raise
        except Exception as err:
            _LOGGER.error("Error fetching Zeekr data: %s", err)
            raise UpdateFailed(f"Error communicating with Zeekr API: {err}") from err

    # ---------- дампы API ----------

    async def _async_save_response_to_file(self, vin: str, data: Dict) -> None:
        """АСИНХРОННО сохраняет ответ сервера в JSON файл (с ротацией)."""
        if not self.responses_dir:
            return

        try:
            await self.hass.async_add_executor_job(
                self._save_response_sync,
                vin,
                data
            )
            _LOGGER.debug("Response auto-saved for %s", vin)
        except Exception as e:
            _LOGGER.error("Failed to save response: %s", e, exc_info=True)

    def _save_response_sync(self, vin: str, data: Dict) -> None:
        """Синхронная часть сохранения (в executor)."""
        filename = f"zeekr_{vin}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        filepath = os.path.join(self.responses_dir, filename)

        response_with_metadata = {
            "_metadata": {
                "saved_at": datetime.now().isoformat(),
                "vin": vin,
                "auto_save": True
            },
            "data": data
        }

        with open(filepath, 'w', encoding='utf-8') as f:
            json.dump(response_with_metadata, f, ensure_ascii=False, indent=2)

        self._rotate_dumps()

    def _rotate_dumps(self) -> None:
        """Батч «В»: держим не более DUMP_KEEP последних дампов."""
        try:
            entries = [
                e for e in os.scandir(self.responses_dir)
                if e.name.startswith('zeekr_') and e.name.endswith('.json')
            ]
            entries.sort(key=lambda e: e.stat().st_mtime, reverse=True)
            for stale in entries[DUMP_KEEP:]:
                os.remove(stale.path)
        except OSError as e:
            _LOGGER.debug("Ротация дампов не удалась: %s", e)
