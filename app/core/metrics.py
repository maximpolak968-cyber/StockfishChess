
# ❌ ФАЙЛ УДАЛЕН - не используется
# При продакшене используйте Prometheus client
    def __init__(self):
        self.counters: Dict[str, int] = {}
        self.timings: Dict[str, list] = {}

    def increment(self, key: str, value: int = 1):
        self.counters[key] = self.counters.get(key, 0) + value

    def record_time(self, key: str, duration: float):
        if key not in self.timings:
            self.timings[key] = []
        self.timings[key].append(duration)
        # Храним только последние 1000 замеров
        if len(self.timings[key]) > 1000:
            self.timings[key] = self.timings[key][-1000:]

    def get_stats(self) -> Dict:
        stats = {"counters": self.counters, "timings": {}}
        for key, values in self.timings.items():
            if values:
                stats["timings"][key] = {
                    "avg": sum(values) / len(values),
                    "min": min(values),
                    "max": max(values),
                    "count": len(values)
                }
        return stats

metrics = Metrics()
