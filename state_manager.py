import random
import time
from datetime import datetime

from astrbot.api import logger

from .cirno_states import CIRNO_STATES, SEASON_MODIFIERS


def _get_season() -> str:
    month = datetime.now().month
    if month in (3, 4, 5):
        return "spring"
    elif month in (6, 7, 8):
        return "summer"
    elif month in (9, 10, 11):
        return "autumn"
    else:
        return "winter"


class CirnoStateManager:
    def __init__(
        self,
        *,
        min_state_duration: int = 1800,
        transition_rate: float = 0.05,
        max_transition_chance: float = 0.3,
        enable_season: bool = True,
    ):
        self.current_state = next(iter(CIRNO_STATES))
        self.state_entered_at = time.time()
        self.min_state_duration = min_state_duration
        self.transition_rate = transition_rate
        self.max_transition_chance = max_transition_chance
        self.enable_season = enable_season

    def maybe_transition(self) -> bool:
        now = time.time()
        if now - self.state_entered_at < self.min_state_duration:
            return False

        hours_in_state = (now - self.state_entered_at) / 3600
        transition_chance = min(
            self.max_transition_chance,
            self.transition_rate * hours_in_state,
        )

        if random.random() < transition_chance:
            old_state = self.current_state
            old_label = CIRNO_STATES[old_state]["label"]
            self._pick_new_state()
            if self.current_state != old_state:
                new_label = CIRNO_STATES[self.current_state]["label"]
                logger.info(
                    f"[琪露诺状态切换] {old_label}({old_state}) -> {new_label}({self.current_state})"
                    f" | 已持续 {hours_in_state:.1f}h, 切换概率 {transition_chance:.2%}"
                )
                return True
        return False

    @staticmethod
    def _is_active_hour(hours: tuple, hour: int) -> bool:
        if len(hours) == 2:
            start, end = hours
            if start < end:
                return start <= hour < end
            return hour >= start or hour < end
        return any(abs(hour - h) <= 1 for h in hours)

    def _pick_new_state(self):
        now = datetime.now()
        hour = now.hour
        is_weekday = now.weekday() < 5
        modifier = {}
        if self.enable_season:
            season = _get_season()
            modifier = SEASON_MODIFIERS.get(season, {})
        category_mult = modifier.get("category_weight_multiplier", {})
        state_override = modifier.get("state_weight_override", {})

        candidates = {}
        for state_id, state in CIRNO_STATES.items():
            if state_id == self.current_state:
                continue
            if not self._is_active_hour(state["active_hours"], hour):
                continue
            if state.get("weekday_only") and not is_weekday:
                continue
            if state_id in state_override:
                w = state_override[state_id]
            else:
                w = state["weight"]
                cat = state.get("category")
                if cat and cat in category_mult:
                    w *= category_mult[cat]
            candidates[state_id] = w

        if not candidates:
            return

        total = sum(candidates.values())
        if total <= 0:
            return
        r = random.random() * total
        cumulative = 0.0
        for state_id, weight in candidates.items():
            cumulative += weight
            if r <= cumulative:
                self.current_state = state_id
                self.state_entered_at = time.time()
                return


    _CATEGORY_STYLE = {
        "lake": "说话比较放松随意。",
        "adventure": "句子短、感叹号多、容易兴奋、节奏快。",
        "social": "话相对多一点、爱接话、问句多。",
        "daily": "日常口吻、不夸张、不刻意。",
        "school": "带点偷懒、抱怨的小学生口吻。",
        "rare": "语气带点好奇、惊讶或神神叨叨。",
        "rest": "懒懒的、爱用省略号、容易走神跑题，但话还是不多。",
    }

    def get_prompt_injection(self) -> str:
        state = CIRNO_STATES[self.current_state]
        text = f"【当前状态：{state['label']}】{state['prompt_inject']}"
        style = self._CATEGORY_STYLE.get(state.get("category", ""), "")
        if style:
            text += f"\n这种状态下你的说话特点：{style}"

        if self.enable_season and random.random() < 0.25:
            season = _get_season()
            modifier = SEASON_MODIFIERS.get(season)
            if modifier and modifier.get("extra_prompt"):
                text += f"\n{modifier['extra_prompt']}"

        return text

    def get_debug_info(self) -> dict:
        state = CIRNO_STATES.get(self.current_state, {"label": "未知"})
        duration = time.time() - self.state_entered_at
        return {
            "state_id": self.current_state,
            "state_label": state["label"],
            "duration_hours": int(duration // 3600),
            "duration_minutes": int((duration % 3600) // 60),
            "season": _get_season() if self.enable_season else "disabled",
        }

    def to_dict(self) -> dict:
        return {
            "current_state": self.current_state,
            "state_entered_at": self.state_entered_at,
        }

    def from_dict(self, data: dict):
        default_state = next(iter(CIRNO_STATES))
        self.current_state = data.get("current_state", default_state)
        try:
            self.state_entered_at = float(data.get("state_entered_at", time.time()))
        except (TypeError, ValueError):
            self.state_entered_at = time.time()
        if self.current_state not in CIRNO_STATES:
            self.current_state = default_state
            self.state_entered_at = time.time()
