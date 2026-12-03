import logging
from dataclasses import dataclass

from fusionsolar_client import GridReading
from meross_client import MerossClientWrapper

logger = logging.getLogger(__name__)


@dataclass
class ControlConfig:
    turn_on_threshold_kw: float
    turn_off_threshold_kw: float
    hysteresis_count: int


class Controller:
    def __init__(self, meross: MerossClientWrapper, cfg: ControlConfig):
        self._meross = meross
        self._cfg = cfg
        self._above_count = 0

    def reset_hysteresis(self) -> None:
        self._above_count = 0

    async def process(self, reading: GridReading) -> None:
        if reading.is_stale:
            logger.warning("Stale data — skipping control decision")
            return

        current_state = await self._meross.get_state()
        kw = reading.power_kw

        if kw < self._cfg.turn_off_threshold_kw:
            self._above_count = 0
            new_state = "OFF"
            if current_state:
                logger.info(
                    "gridPower=%.3fkW below turn_off threshold (%.3f) → turning OFF",
                    kw, self._cfg.turn_off_threshold_kw,
                )
                await self._meross.turn_off()
            else:
                logger.debug("gridPower=%.3fkW, plug already OFF", kw)
            return

        if kw > self._cfg.turn_on_threshold_kw:
            self._above_count += 1
        else:
            self._above_count = 0

        needed = self._cfg.hysteresis_count
        plug_label = "ON" if current_state else "OFF"
        logger.info(
            "gridPower=%+.3fkW | hysteresis=%d/%d | plug=%s",
            kw, self._above_count, needed, plug_label,
        )

        if self._above_count >= needed:
            if not current_state:
                logger.info("Hysteresis satisfied (%d/%d) → turning ON", self._above_count, needed)
                await self._meross.turn_on()
            self._above_count = 0
