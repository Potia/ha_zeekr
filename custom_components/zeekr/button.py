# custom_components/zeekr/button.py
"""Button platform for Zeekr integration"""

import logging
from typing import Any

from homeassistant.components.button import (
    ButtonEntity,
    ButtonDeviceClass,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import ZeekrDataCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
        hass: HomeAssistant,
        config_entry: ConfigType,
        async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Zeekr buttons"""

    coordinator: ZeekrDataCoordinator = hass.data[DOMAIN][config_entry.entry_id]

    entities = []

    # 🎯 ВСЕГДА добавляем глобальную кнопку
    entities.append(ZeekrRefreshButton(coordinator))

    # 🎯 Добавляем кнопку для каждой машины
    def entities_for_vin(vin):
        return [ZeekrRefreshVehicleButton(coordinator, vin)] if vin else []

    known_vins = {vin for vin in coordinator.data if vin}
    for vin in known_vins:
        entities.extend(entities_for_vin(vin))

    # 🎯 ОДНОРАЗОВО добавляем все сущности
    async_add_entities(entities)
    _LOGGER.info("Added %s buttons", len(entities))

    @callback
    def _async_add_new_vins() -> None:
        """Батч «В»: VIN, появившийся после старта (расшарили машину),
        получает сущности без перезагрузки HA."""
        if not coordinator.data:
            return
        new_vins = [v for v in coordinator.data if v not in known_vins]
        if not new_vins:
            return
        known_vins.update(new_vins)
        async_add_entities(e for v in new_vins for e in entities_for_vin(v))

    config_entry.async_on_unload(coordinator.async_add_listener(_async_add_new_vins))



class ZeekrRefreshButton(CoordinatorEntity, ButtonEntity):
    """Global refresh button for all vehicles"""

    _attr_translation_key = "refresh_all"
    _attr_icon = "mdi:refresh"
    _attr_device_class = ButtonDeviceClass.RESTART
    _attr_has_entity_name = False

    def __init__(self, coordinator: ZeekrDataCoordinator):
        """Initialize button"""
        super().__init__(coordinator)
        self.coordinator = coordinator

        # Уникальный ID
        self._attr_unique_id = f"{DOMAIN}_refresh_all"

        # Это общее устройство, не привязано к конкретной машине
        self._attr_device_info = {
            "identifiers": {(DOMAIN, "global")},
            "name": "Zeekr",
            "manufacturer": "Zeekr",
            "model": "API",
        }

    async def async_press(self) -> None:
        """Вызывается когда пользователь нажимает на кнопку"""
        _LOGGER.info("[REFRESH] Принудительное обновление всех автомобилей...")

        try:
            await self.coordinator.async_refresh()
            _LOGGER.info("[REFRESH] Обновление завершено успешно!")
        except Exception as e:
            _LOGGER.error(f"[REFRESH] Ошибка при обновлении: {e}")
            raise


class ZeekrRefreshVehicleButton(CoordinatorEntity, ButtonEntity):
    """Refresh button for individual vehicle"""

    _attr_icon = "mdi:refresh"
    _attr_device_class = ButtonDeviceClass.RESTART
    _attr_has_entity_name = True
    _attr_translation_key = "refresh"

    def __init__(self, coordinator: ZeekrDataCoordinator, vin: str):
        """Initialize button"""
        super().__init__(coordinator)
        self.coordinator = coordinator
        self.vin = vin

        # Уникальный ID
        self._attr_unique_id = f"{DOMAIN}_{vin}_refresh"

        # Привязываем к устройству конкретной машины
        self._attr_device_info = {
            "identifiers": {(DOMAIN, vin)},
            "name": f"Zeekr {vin}",
            "manufacturer": "Zeekr",
            "model": "EV",
        }

    async def async_press(self) -> None:
        """Вызывается когда пользователь нажимает на кнопку"""
        _LOGGER.info(f"[REFRESH] Принудительное обновление для {self.vin}...")

        try:
            await self.coordinator.async_refresh()
            _LOGGER.info(f"[REFRESH] Обновление для {self.vin} завершено!")
        except Exception as e:
            _LOGGER.error(f"[REFRESH] Ошибка при обновлении {self.vin}: {e}")
            raise

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from coordinator"""
        self.async_write_ha_state()