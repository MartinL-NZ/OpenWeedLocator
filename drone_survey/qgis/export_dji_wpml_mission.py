"""QGIS Processing script: Export DJI WPML Mission – Human Readable.

Install: Processing Toolbox -> Scripts -> Add Script to Toolbox... and pick
this file. The mission writing lives in ``drone_survey.wpml``; set the
environment variable ``DRONE_SURVEY_PATH`` to the folder that *contains* the
``drone_survey`` package (the OpenWeedLocator checkout) if QGIS cannot find it.

The tool uses existing waypoint points – it does not generate a survey grid.
"""

import os
import sys

_extra = os.environ.get("DRONE_SURVEY_PATH")
if _extra and _extra not in sys.path:
    sys.path.insert(0, _extra)

from qgis.core import (  # noqa: E402
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterEnum,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterField,
    QgsProcessingParameterFileDestination,
    QgsProcessingParameterNumber,
    QgsProcessingParameterString,
    QgsPointXY,
    QgsProject,
    QgsWkbTypes,
)

from drone_survey import wpml  # noqa: E402

AIRCRAFT_CHOICES = [("M3E", "Mavic 3 Enterprise"), ("M3T", "Mavic 3 Thermal"),
                    ("M3M", "Mavic 3 Multispectral"), ("custom", "Custom (enter enum values)")]
ORDER_CHOICES = ["Along route line (start to end)", "Along route line (end to start)",
                 "By numeric field (ascending)"]
FINISH = list(wpml.FINISH_ACTIONS)
RC_LOST = list(wpml.RC_LOST_ACTIONS)
TURN = list(wpml.TURN_MODES)


class ExportDjiWpmlMission(QgsProcessingAlgorithm):
    POINTS, ROUTE, ORDER_MODE, ORDER_FIELD = "POINTS", "ROUTE", "ORDER_MODE", "ORDER_FIELD"
    AIRCRAFT, DRONE_ENUM, DRONE_SUB, PAYLOAD_ENUM = "AIRCRAFT", "DRONE_ENUM", "DRONE_SUB", "PAYLOAD_ENUM"
    HEIGHT, SPEED, PITCH, PHOTOS = "HEIGHT", "SPEED", "PITCH", "PHOTOS"
    TAKEOFF, RTH, FINISH_ACT, RC_LOST_ACT, TURN_MODE = "TAKEOFF", "RTH", "FINISH", "RC_LOST", "TURN"
    FIELD_ID, OUTPUT = "FIELD_ID", "OUTPUT"

    def name(self):
        return "export_dji_wpml_mission"

    def displayName(self):
        return "Export DJI WPML Mission – Human Readable"

    def group(self):
        return "Drone survey"

    def groupId(self):
        return "drone_survey"

    def shortHelpString(self):
        return ("Orders existing waypoints (along a route line or by a numeric field), applies "
                "Mavic 3 Enterprise/Thermal/Multispectral settings, tags each photo with the "
                "Field ID and writes a DJI KMZ. Heights are relative to take-off. Validate the "
                "mission in DJI Pilot 2 before flight.")

    def createInstance(self):
        return ExportDjiWpmlMission()

    def initAlgorithm(self, config=None):
        P = self.addParameter
        P(QgsProcessingParameterFeatureSource(self.POINTS, "Waypoint point layer (≥ 2 points)",
                                              [QgsProcessing.TypeVectorPoint]))
        P(QgsProcessingParameterEnum(self.ORDER_MODE, "Waypoint order", ORDER_CHOICES, defaultValue=0))
        P(QgsProcessingParameterFeatureSource(self.ROUTE, "Route line layer (exactly one line)",
                                              [QgsProcessing.TypeVectorLine], optional=True))
        P(QgsProcessingParameterField(self.ORDER_FIELD, "Numeric order field", parentLayerParameterName=self.POINTS,
                                      type=QgsProcessingParameterField.Numeric, optional=True))
        P(QgsProcessingParameterString(self.FIELD_ID, "Field ID / image suffix",
                                       defaultValue="Bejo Field Reference 247604 - NZ"))
        P(QgsProcessingParameterEnum(self.AIRCRAFT, "Aircraft", [c[1] for c in AIRCRAFT_CHOICES], defaultValue=0))
        for key, label in ((self.DRONE_ENUM, "Custom drone enum"), (self.DRONE_SUB, "Custom drone sub-type enum"),
                           (self.PAYLOAD_ENUM, "Custom payload enum")):
            P(QgsProcessingParameterNumber(key, label, QgsProcessingParameterNumber.Integer, optional=True))
        D = QgsProcessingParameterNumber.Double
        P(QgsProcessingParameterNumber(self.HEIGHT, "Flight height above take-off (m)", D, 30, minValue=2, maxValue=500))
        P(QgsProcessingParameterNumber(self.SPEED, "Speed (m/s)", D, 5, minValue=1, maxValue=15))
        P(QgsProcessingParameterNumber(self.PITCH, "Camera angle (°, -90 = straight down)", D, -90,
                                       minValue=-90, maxValue=35))
        P(QgsProcessingParameterBoolean(self.PHOTOS, "Take a photo at each waypoint", True))
        P(QgsProcessingParameterNumber(self.TAKEOFF, "Safe take-off height (m)", D, 20, minValue=1.2, maxValue=1500))
        P(QgsProcessingParameterNumber(self.RTH, "Return-to-home height (m)", D, 50, minValue=2, maxValue=1500))
        P(QgsProcessingParameterEnum(self.FINISH_ACT, "When the mission ends", FINISH, defaultValue=0))
        P(QgsProcessingParameterEnum(self.RC_LOST_ACT, "If controller signal is lost", RC_LOST, defaultValue=0))
        P(QgsProcessingParameterEnum(self.TURN_MODE, "Waypoint behaviour", TURN, defaultValue=0))
        P(QgsProcessingParameterFileDestination(self.OUTPUT, "Output KMZ", "DJI KMZ (*.kmz)"))

    def processAlgorithm(self, parameters, context, feedback):
        src = self.parameterAsSource(parameters, self.POINTS, context)
        if src is None:
            raise QgsProcessingException("Waypoint layer is required")
        feats = list(src.getFeatures())
        if len(feats) < 2:
            raise QgsProcessingException("Waypoint layer needs at least two points")

        mode = self.parameterAsEnum(parameters, self.ORDER_MODE, context)
        pts = []
        for f in feats:
            g = f.geometry()
            if g.isMultipart():
                g = g.asGeometryCollection()[0]
            p = g.asPoint()
            pts.append((f, wpml.Waypoint(p.x(), p.y())))

        if mode in (0, 1):
            route = self.parameterAsSource(parameters, self.ROUTE, context)
            if route is None:
                raise QgsProcessingException("Route ordering needs a route line layer")
            lines = list(route.getFeatures())
            if len(lines) != 1:
                raise QgsProcessingException(f"Route layer must contain exactly one line (found {len(lines)})")
            lg = lines[0].geometry()
            if route.sourceCrs() != src.sourceCrs():
                lg.transform(QgsCoordinateTransform(route.sourceCrs(), src.sourceCrs(), context.transformContext()))
            if QgsWkbTypes.isMultiType(lg.wkbType()):
                verts = [v for part in lg.asMultiPolyline() for v in part]
            else:
                verts = lg.asPolyline()
            ordered = wpml.order_along_line([wp for _, wp in pts], [(v.x(), v.y()) for v in verts],
                                            reverse=(mode == 1))
        else:
            fname = self.parameterAsString(parameters, self.ORDER_FIELD, context)
            if not fname:
                raise QgsProcessingException("Numeric ordering needs an order field")
            try:
                ordered = wpml.order_by_field([(wp, float(f[fname])) for f, wp in pts])
            except (TypeError, ValueError):
                raise QgsProcessingException(f"Field {fname!r} has empty or non-numeric values")

        xform = QgsCoordinateTransform(src.sourceCrs(), QgsCoordinateReferenceSystem("EPSG:4326"),
                                       QgsProject.instance())
        wgs = []
        for wp in ordered:
            p = xform.transform(QgsPointXY(wp.lon, wp.lat))
            wgs.append(wpml.Waypoint(p.x(), p.y()))

        aircraft = AIRCRAFT_CHOICES[self.parameterAsEnum(parameters, self.AIRCRAFT, context)][0]

        def opt_int(key):
            v = parameters.get(key)
            return None if v in (None, "") else self.parameterAsInt(parameters, key, context)

        settings = wpml.MissionSettings(
            field_id=self.parameterAsString(parameters, self.FIELD_ID, context),
            aircraft=aircraft,
            custom_drone_enum=opt_int(self.DRONE_ENUM),
            custom_drone_sub_enum=opt_int(self.DRONE_SUB),
            custom_payload_enum=opt_int(self.PAYLOAD_ENUM),
            height_m=self.parameterAsDouble(parameters, self.HEIGHT, context),
            speed_ms=self.parameterAsDouble(parameters, self.SPEED, context),
            gimbal_pitch_deg=self.parameterAsDouble(parameters, self.PITCH, context),
            take_photos=self.parameterAsBool(parameters, self.PHOTOS, context),
            takeoff_security_height_m=self.parameterAsDouble(parameters, self.TAKEOFF, context),
            rth_height_m=self.parameterAsDouble(parameters, self.RTH, context),
            finish_action=FINISH[self.parameterAsEnum(parameters, self.FINISH_ACT, context)],
            rc_lost_action=RC_LOST[self.parameterAsEnum(parameters, self.RC_LOST_ACT, context)],
            turn_mode=TURN[self.parameterAsEnum(parameters, self.TURN_MODE, context)],
            author="QGIS",
        )
        out = self.parameterAsFileOutput(parameters, self.OUTPUT, context)
        try:
            path = wpml.write_kmz(wpml.Mission(settings, wgs), out)
        except ValueError as e:
            raise QgsProcessingException(str(e))
        feedback.pushInfo(f"Wrote {len(wgs)} waypoints to {path}")
        feedback.pushInfo("Validate the mission in DJI Pilot 2 before flight.")
        return {self.OUTPUT: str(path)}
