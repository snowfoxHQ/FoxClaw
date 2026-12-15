"""
Foxclaw 行程子系统 — Itinerary Runtime
行程行为操作系统:采集行程点 → 路线优化 → 冲突/可达检测 → 行程守门人。
距离与时间按坐标做直线估算,不接任何外部地图服务。
"""

import csv
from datetime import datetime
from pathlib import Path

from .models import ItineraryVerdict, Waypoint
from .reasoning import ItineraryReasoning


class ItineraryRuntime:
    """行政 Agent 的行程内核。"""

    def __init__(self, hmr=None):
        self.waypoints: list = []
        self.reasoning = ItineraryReasoning()
        self.hmr = hmr

    def add_waypoint(self, name: str, address: str = "", lng: float | None = None,
                     lat: float | None = None, start_time: str | None = None,
                     duration_min: int = 0, city: str = "") -> dict:
        wp = Waypoint(name=name, address=address, lng=lng, lat=lat,
                      start_time=start_time, duration_min=duration_min, city=city)
        self.waypoints.append(wp)
        if self.hmr:
            try:
                self.hmr.ingest(content=f"行程:{name} @ {address or wp.coord_str} "
                                        f"{start_time or ''}",
                                type="task", agent_id="office",
                                title=f"行程_{name}", tags=["itinerary"])
            except Exception:
                pass
        return wp.to_dict()

    def import_csv(self, path: str) -> int:
        """CSV 导入。列:name,address,lng,lat,start_time,duration_min,city"""
        count = 0
        with open(Path(path), encoding="utf-8") as f:
            for row in csv.DictReader(f):
                self.add_waypoint(
                    name=row["name"], address=row.get("address", ""),
                    lng=float(row["lng"]) if row.get("lng") else None,
                    lat=float(row["lat"]) if row.get("lat") else None,
                    start_time=row.get("start_time") or None,
                    duration_min=int(row.get("duration_min") or 0),
                    city=row.get("city", ""))
                count += 1
        return count

    def real_leg(self, a: Waypoint, b: Waypoint, mode: str = "driving"):
        """两点路线:按坐标直线估算(名称沿用历史,已无外部路线服务)。"""
        return self.reasoning.estimate_leg(a, b, mode)

    def plan(self, mode: str = "driving", optimize: bool = True) -> dict:
        """完整行程规划:优化顺序 + 冲突检测 + 聚类 + 守门人裁决。"""
        opt = (self.reasoning.optimize_order(self.waypoints, mode)
               if optimize else None)
        conflicts = self.reasoning.detect_conflicts(self.waypoints, mode)
        clusters = self.reasoning.cluster_by_proximity(self.waypoints)
        dens = self.reasoning.density(self.waypoints, mode)
        verdicts = self._gatekeeper(conflicts, clusters, dens)
        return {
            "waypoint_count": len(self.waypoints),
            "optimized_route": opt,
            "conflicts": conflicts,
            "proximity_clusters": clusters,
            "density": dens,
            "gatekeeper_verdicts": [v.to_dict() for v in verdicts],
            "map_data": self._to_map_data(opt),
        }

    def mark_visited(self, waypoint_id: str,
                     actual_arrival: str | None = None) -> dict | None:
        """记录已访问点与真实到达时间;不改写已有点位的历史值。"""
        wp = next((w for w in self.waypoints if w.id == waypoint_id), None)
        if wp is None:
            return None
        wp.visited = True
        wp.actual_arrival = actual_arrival or datetime.now().isoformat()
        return wp.to_dict()

    def replan(self, mode: str = "driving") -> dict:
        """基于未访问点重新规划;已访问点与真实到达时间保留。"""
        original = self.waypoints
        remaining = [w for w in original if not w.visited]
        self.waypoints = remaining
        try:
            result = self.plan(mode=mode)
        finally:
            self.waypoints = original
        result["visited_count"] = len(original) - len(remaining)
        result["remaining_waypoint_ids"] = [w.id for w in remaining]
        return result

    def _gatekeeper(self, conflicts, clusters, dens) -> list:
        verdicts = []
        for c in conflicts:
            if c["type"] == "time_conflict":
                verdicts.append(ItineraryVerdict(
                    rule_id="time_conflict", action="time_conflict",
                    severity="critical", message=c["reason"], waypoint_ids=c["ids"]))
            elif c["type"] == "unreachable":
                verdicts.append(ItineraryVerdict(
                    rule_id="unreachable", action="unreachable",
                    severity="critical", message=c["reason"], waypoint_ids=c["ids"]))
        if dens["cross_city"]:
            verdicts.append(ItineraryVerdict(
                rule_id="cross_city", action="cross_city", severity="warn",
                message=f"行程跨城市:{','.join(dens['cities'])},注意城际交通时间",
                payload={"cities": dens["cities"]}))
        if dens["total_commute_min"] > 180:
            verdicts.append(ItineraryVerdict(
                rule_id="too_dense", action="too_dense", severity="warn",
                message=f"总通勤 {dens['total_commute_min']:.0f} 分钟过长,建议精简或分天",
                payload=dens))
        for cl in clusters:
            verdicts.append(ItineraryVerdict(
                rule_id="reorder", action="suggest_reorder", severity="info",
                message=f"这几处相近,建议顺路一起办:{' · '.join(cl)}",
                payload={"cluster": cl}))
        return verdicts

    def _to_map_data(self, opt) -> list:
        """转成前端地图数据(POI + route 折线)。"""
        data = []
        for wp in self.waypoints:
            if wp.has_coord:
                data.append({"type": "poi", "lnglat": [wp.lng, wp.lat],
                             "text": wp.name, "remark": wp.address or wp.note})
        if opt and opt.get("legs"):
            id2wp = {w.id: w for w in self.waypoints}
            for leg in opt["legs"]:
                a, b = id2wp.get(leg["from_id"]), id2wp.get(leg["to_id"])
                if a and b and a.has_coord and b.has_coord:
                    data.append({"type": "route", "routeType": leg["mode"],
                                 "start": [a.lng, a.lat], "end": [b.lng, b.lat],
                                 "remark": f"{a.name}→{b.name}"})
        return data

    def status(self) -> dict:
        return {"waypoints": len(self.waypoints),
                "with_coord": sum(1 for w in self.waypoints if w.has_coord)}
