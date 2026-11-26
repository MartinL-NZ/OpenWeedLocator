"""Build DJI WPML waypoint missions (KMZ) without QGIS.

The QGIS tool in ``drone_survey/qgis`` only orders points and collects the
settings; everything that writes the mission lives here so it can be tested.

A KMZ is a zip containing ``wpmz/template.kml`` and ``wpmz/waylines.wpml``.
Heights are *relative to take-off* (``relativeToStartPoint``), not terrain
following. Always validate the exported mission in DJI Pilot 2 before flight.
"""

from __future__ import annotations

import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape

from .fieldid import photo_suffix

WPML_NS = "http://www.dji.com/wpmz/1.0.2"
KML_NS = "http://www.opengis.net/kml/2.2"


@dataclass(frozen=True)
class AircraftPreset:
    label: str
    drone_enum: int
    drone_sub_enum: int
    payload_enum: int
    payload_position: int = 0


# DJI enum values for the Mavic 3 Enterprise series (WPML droneInfo/payloadInfo).
AIRCRAFT_PRESETS: dict[str, AircraftPreset] = {
    "M3E": AircraftPreset("Mavic 3 Enterprise", 77, 0, 66),
    "M3T": AircraftPreset("Mavic 3 Thermal", 77, 1, 67),
    "M3M": AircraftPreset("Mavic 3 Multispectral", 77, 2, 68),
}

FINISH_ACTIONS = {
    "Return to home": "goHome",
    "Land": "autoLand",
    "Hover (no action)": "noAction",
    "Fly to first waypoint": "gotoFirstWaypoint",
}

RC_LOST_ACTIONS = {
    "Return to home": ("executeLostAction", "goBack"),
    "Land": ("executeLostAction", "landing"),
    "Hover": ("executeLostAction", "hover"),
    "Continue mission": ("goContinue", "goBack"),
}

TURN_MODES = {
    "Stop at each waypoint": "toPointAndStopWithDiscontinuityCurvature",
    "Fly smoothly through waypoints": "toPointAndPassWithContinuityCurvature",
}


@dataclass
class MissionSettings:
    field_id: str
    aircraft: str = "M3E"  # key of AIRCRAFT_PRESETS, or "custom"
    custom_drone_enum: int | None = None
    custom_drone_sub_enum: int | None = None
    custom_payload_enum: int | None = None
    height_m: float = 30.0  # above take-off
    speed_ms: float = 5.0
    gimbal_pitch_deg: float = -90.0  # -90 = nadir
    take_photos: bool = True
    takeoff_security_height_m: float = 20.0
    rth_height_m: float = 50.0
    finish_action: str = "Return to home"
    rc_lost_action: str = "Return to home"
    turn_mode: str = "Stop at each waypoint"
    author: str = "drone_survey"

    def aircraft_enums(self) -> tuple[int, int, int, int]:
        if self.aircraft == "custom":
            if None in (self.custom_drone_enum, self.custom_drone_sub_enum, self.custom_payload_enum):
                raise ValueError("Custom aircraft needs drone, sub-type and payload enum values")
            return (self.custom_drone_enum, self.custom_drone_sub_enum, self.custom_payload_enum, 0)
        try:
            p = AIRCRAFT_PRESETS[self.aircraft]
        except KeyError:
            raise ValueError(f"Unknown aircraft preset {self.aircraft!r}") from None
        return (p.drone_enum, p.drone_sub_enum, p.payload_enum, p.payload_position)

    def validate(self) -> None:
        if not self.field_id.strip():
            raise ValueError("Field ID is required")
        if not 2 <= self.height_m <= 500:
            raise ValueError("Height must be 2-500 m above take-off")
        if not 1 <= self.speed_ms <= 15:
            raise ValueError("Speed must be 1-15 m/s")
        if not -90 <= self.gimbal_pitch_deg <= 35:
            raise ValueError("Gimbal pitch must be between -90 and 35 degrees")
        if not 1.2 <= self.takeoff_security_height_m <= 1500:
            raise ValueError("Safe take-off height must be 1.2-1500 m")
        if not 2 <= self.rth_height_m <= 1500:
            raise ValueError("Return-to-home height must be 2-1500 m")
        for value, table, name in (
            (self.finish_action, FINISH_ACTIONS, "mission-end action"),
            (self.rc_lost_action, RC_LOST_ACTIONS, "signal-loss action"),
            (self.turn_mode, TURN_MODES, "waypoint behaviour"),
        ):
            if value not in table:
                raise ValueError(f"Unknown {name} {value!r}; choose one of {list(table)}")
        self.aircraft_enums()


@dataclass
class Waypoint:
    lon: float
    lat: float


@dataclass
class Mission:
    settings: MissionSettings
    waypoints: list[Waypoint] = field(default_factory=list)

    def validate(self) -> None:
        self.settings.validate()
        if len(self.waypoints) < 2:
            raise ValueError("A mission needs at least two waypoints")
        for i, wp in enumerate(self.waypoints):
            if not (-180 <= wp.lon <= 180 and -90 <= wp.lat <= 90):
                raise ValueError(f"Waypoint {i} is not a WGS84 lon/lat coordinate: {wp}")


def _mission_config(s: MissionSettings) -> str:
    drone, sub, payload, pos = s.aircraft_enums()
    exit_on_lost, lost_action = RC_LOST_ACTIONS[s.rc_lost_action]
    return f"""    <wpml:missionConfig>
      <wpml:flyToWaylineMode>safely</wpml:flyToWaylineMode>
      <wpml:finishAction>{FINISH_ACTIONS[s.finish_action]}</wpml:finishAction>
      <wpml:exitOnRCLost>{exit_on_lost}</wpml:exitOnRCLost>
      <wpml:executeRCLostAction>{lost_action}</wpml:executeRCLostAction>
      <wpml:takeOffSecurityHeight>{s.takeoff_security_height_m:g}</wpml:takeOffSecurityHeight>
      <wpml:globalTransitionalSpeed>{s.speed_ms:g}</wpml:globalTransitionalSpeed>
      <wpml:globalRTHHeight>{s.rth_height_m:g}</wpml:globalRTHHeight>
      <wpml:droneInfo>
        <wpml:droneEnumValue>{drone}</wpml:droneEnumValue>
        <wpml:droneSubEnumValue>{sub}</wpml:droneSubEnumValue>
      </wpml:droneInfo>
      <wpml:payloadInfo>
        <wpml:payloadEnumValue>{payload}</wpml:payloadEnumValue>
        <wpml:payloadPositionIndex>{pos}</wpml:payloadPositionIndex>
      </wpml:payloadInfo>
    </wpml:missionConfig>"""


def _actions(s: MissionSettings, index: int, photo_seq: int) -> str:
    if not s.take_photos:
        return ""
    _, _, _, pos = s.aircraft_enums()
    suffix = escape(photo_suffix(s.field_id, photo_seq))
    return f"""
        <wpml:actionGroup>
          <wpml:actionGroupId>{index}</wpml:actionGroupId>
          <wpml:actionGroupStartIndex>{index}</wpml:actionGroupStartIndex>
          <wpml:actionGroupEndIndex>{index}</wpml:actionGroupEndIndex>
          <wpml:actionGroupMode>sequence</wpml:actionGroupMode>
          <wpml:actionTrigger>
            <wpml:actionTriggerType>reachPoint</wpml:actionTriggerType>
          </wpml:actionTrigger>
          <wpml:action>
            <wpml:actionId>0</wpml:actionId>
            <wpml:actionActuatorFunc>gimbalRotate</wpml:actionActuatorFunc>
            <wpml:actionActuatorFuncParam>
              <wpml:gimbalRotateMode>absoluteAngle</wpml:gimbalRotateMode>
              <wpml:gimbalPitchRotateEnable>1</wpml:gimbalPitchRotateEnable>
              <wpml:gimbalPitchRotateAngle>{s.gimbal_pitch_deg:g}</wpml:gimbalPitchRotateAngle>
              <wpml:gimbalRollRotateEnable>0</wpml:gimbalRollRotateEnable>
              <wpml:gimbalRollRotateAngle>0</wpml:gimbalRollRotateAngle>
              <wpml:gimbalYawRotateEnable>0</wpml:gimbalYawRotateEnable>
              <wpml:gimbalYawRotateAngle>0</wpml:gimbalYawRotateAngle>
              <wpml:gimbalRotateTimeEnable>0</wpml:gimbalRotateTimeEnable>
              <wpml:gimbalRotateTime>0</wpml:gimbalRotateTime>
              <wpml:payloadPositionIndex>{pos}</wpml:payloadPositionIndex>
            </wpml:actionActuatorFuncParam>
          </wpml:action>
          <wpml:action>
            <wpml:actionId>1</wpml:actionId>
            <wpml:actionActuatorFunc>takePhoto</wpml:actionActuatorFunc>
            <wpml:actionActuatorFuncParam>
              <wpml:fileSuffix>{suffix}</wpml:fileSuffix>
              <wpml:payloadPositionIndex>{pos}</wpml:payloadPositionIndex>
            </wpml:actionActuatorFuncParam>
          </wpml:action>
        </wpml:actionGroup>"""


def _placemark(s: MissionSettings, wp: Waypoint, index: int, template: bool) -> str:
    turn = TURN_MODES[s.turn_mode]
    height_tag = "height" if template else "executeHeight"
    body = f"""
      <Placemark>
        <Point>
          <coordinates>{wp.lon:.8f},{wp.lat:.8f}</coordinates>
        </Point>
        <wpml:index>{index}</wpml:index>
        <wpml:{height_tag}>{s.height_m:g}</wpml:{height_tag}>
        <wpml:waypointSpeed>{s.speed_ms:g}</wpml:waypointSpeed>
        <wpml:waypointHeadingParam>
          <wpml:waypointHeadingMode>followWayline</wpml:waypointHeadingMode>
        </wpml:waypointHeadingParam>
        <wpml:waypointTurnParam>
          <wpml:waypointTurnMode>{turn}</wpml:waypointTurnMode>
          <wpml:waypointTurnDampingDist>0</wpml:waypointTurnDampingDist>
        </wpml:waypointTurnParam>
        <wpml:useStraightLine>1</wpml:useStraightLine>"""
    if template:
        body += """
        <wpml:useGlobalHeight>1</wpml:useGlobalHeight>
        <wpml:useGlobalSpeed>1</wpml:useGlobalSpeed>
        <wpml:useGlobalHeadingParam>1</wpml:useGlobalHeadingParam>
        <wpml:useGlobalTurnParam>1</wpml:useGlobalTurnParam>"""
    body += _actions(s, index, index + 1) + "\n      </Placemark>"
    return body


def build_template_kml(mission: Mission, timestamp_ms: int | None = None) -> str:
    s = mission.settings
    ts = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000)
    drone, sub, payload, pos = s.aircraft_enums()
    placemarks = "".join(_placemark(s, wp, i, True) for i, wp in enumerate(mission.waypoints))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="{KML_NS}" xmlns:wpml="{WPML_NS}">
  <Document>
    <wpml:author>{escape(s.author)}</wpml:author>
    <wpml:createTime>{ts}</wpml:createTime>
    <wpml:updateTime>{ts}</wpml:updateTime>
{_mission_config(s)}
    <Folder>
      <wpml:templateType>waypoint</wpml:templateType>
      <wpml:templateId>0</wpml:templateId>
      <wpml:waylineCoordinateSysParam>
        <wpml:coordinateMode>WGS84</wpml:coordinateMode>
        <wpml:heightMode>relativeToStartPoint</wpml:heightMode>
      </wpml:waylineCoordinateSysParam>
      <wpml:autoFlightSpeed>{s.speed_ms:g}</wpml:autoFlightSpeed>
      <wpml:globalHeight>{s.height_m:g}</wpml:globalHeight>
      <wpml:caliFlightEnable>0</wpml:caliFlightEnable>
      <wpml:gimbalPitchMode>usePointSetting</wpml:gimbalPitchMode>
      <wpml:globalWaypointHeadingParam>
        <wpml:waypointHeadingMode>followWayline</wpml:waypointHeadingMode>
      </wpml:globalWaypointHeadingParam>
      <wpml:globalWaypointTurnMode>{TURN_MODES[s.turn_mode]}</wpml:globalWaypointTurnMode>
      <wpml:globalUseStraightLine>1</wpml:globalUseStraightLine>
      <wpml:payloadParam>
        <wpml:payloadPositionIndex>{pos}</wpml:payloadPositionIndex>
        <wpml:imageFormat>visable</wpml:imageFormat>
      </wpml:payloadParam>{placemarks}
    </Folder>
  </Document>
</kml>
"""


def build_waylines_wpml(mission: Mission) -> str:
    s = mission.settings
    placemarks = "".join(_placemark(s, wp, i, False) for i, wp in enumerate(mission.waypoints))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="{KML_NS}" xmlns:wpml="{WPML_NS}">
  <Document>
{_mission_config(s)}
    <Folder>
      <wpml:templateId>0</wpml:templateId>
      <wpml:executeHeightMode>relativeToStartPoint</wpml:executeHeightMode>
      <wpml:waylineId>0</wpml:waylineId>
      <wpml:autoFlightSpeed>{s.speed_ms:g}</wpml:autoFlightSpeed>{placemarks}
    </Folder>
  </Document>
</kml>
"""


def write_kmz(mission: Mission, path: str | Path) -> Path:
    """Validate ``mission`` and write it as a DJI KMZ. Returns the path."""
    mission.validate()
    path = Path(path)
    if path.suffix.lower() != ".kmz":
        path = path.with_suffix(".kmz")
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("wpmz/template.kml", build_template_kml(mission))
        z.writestr("wpmz/waylines.wpml", build_waylines_wpml(mission))
    return path


# ---------------------------------------------------------------- ordering

def order_by_field(points: list[tuple[Waypoint, float]]) -> list[Waypoint]:
    """Sort ``(waypoint, order_value)`` pairs ascending; ties keep input order."""
    return [wp for wp, _ in sorted(points, key=lambda p: p[1])]


def order_along_line(points: list[Waypoint], line: list[tuple[float, float]],
                     reverse: bool = False) -> list[Waypoint]:
    """Rank points by their projected distance along a polyline.

    ``line`` is a list of (x, y) vertices in the *same projected CRS* as the
    points (the QGIS tool passes layer coordinates before reprojecting). The
    route only determines the order – no intermediate points are added.
    """
    if len(line) < 2:
        raise ValueError("Route line needs at least two vertices")

    def chainage(px: float, py: float) -> float:
        best_d2, best_m, run = float("inf"), 0.0, 0.0
        for (x1, y1), (x2, y2) in zip(line, line[1:]):
            dx, dy = x2 - x1, y2 - y1
            seg2 = dx * dx + dy * dy
            t = 0.0 if seg2 == 0 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / seg2))
            cx, cy = x1 + t * dx, y1 + t * dy
            d2 = (px - cx) ** 2 + (py - cy) ** 2
            seg = seg2 ** 0.5
            if d2 < best_d2:
                best_d2, best_m = d2, run + t * seg
            run += seg
        return best_m

    ranked = sorted(points, key=lambda wp: chainage(wp.lon, wp.lat), reverse=reverse)
    return ranked
