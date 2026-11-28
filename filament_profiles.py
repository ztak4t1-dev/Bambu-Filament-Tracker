"""Built-in Bambu Studio filament profile IDs reported by AMS and external trays."""

# Source: Bambu Studio 02.07.01.62, BBL profile package 02.07.00.08.
# https://github.com/bambulab/BambuStudio/tree/v02.07.01.62/resources/profiles/BBL/filament
# Two older official profiles from the local installation: GFA03 and GFN07.
# https://github.com/bambulab/BambuStudio/tree/90ffa139a54a9efc98e35ea4e96fac7668a17bd3/resources/profiles/BBL/filament
# Entries agree across the packaged presets and their inherited printer/nozzle variants.
# A generic profile identifies no manufacturer. User-defined IDs have no catalog entry.
_PROFILES = {
    "GFA00": ("Bambu PLA Basic", "Bambu Lab"),
    "GFA01": ("Bambu PLA Matte", "Bambu Lab"),
    "GFA02": ("Bambu PLA Metal", "Bambu Lab"),
    "GFA03": ("Bambu PLA Impact", "Bambu Lab"),
    "GFA05": ("Bambu PLA Silk", "Bambu Lab"),
    "GFA06": ("Bambu PLA Silk+", "Bambu Lab"),
    "GFA07": ("Bambu PLA Marble", "Bambu Lab"),
    "GFA08": ("Bambu PLA Sparkle", "Bambu Lab"),
    "GFA09": ("Bambu PLA Tough", "Bambu Lab"),
    "GFA10": ("Bambu PLA Tough+", "Bambu Lab"),
    "GFA11": ("Bambu PLA Aero", "Bambu Lab"),
    "GFA12": ("Bambu PLA Glow", "Bambu Lab"),
    "GFA13": ("Bambu PLA Dynamic", "Bambu Lab"),
    "GFA15": ("Bambu PLA Galaxy", "Bambu Lab"),
    "GFA16": ("Bambu PLA Wood", "Bambu Lab"),
    "GFA17": ("Bambu PLA Translucent", "Bambu Lab"),
    "GFA18": ("Bambu PLA Lite", "Bambu Lab"),
    "GFA19": ("Bambu PLA Pure", "Bambu Lab"),
    "GFA50": ("Bambu PLA-CF", "Bambu Lab"),
    "GFB00": ("Bambu ABS", "Bambu Lab"),
    "GFB01": ("Bambu ASA", "Bambu Lab"),
    "GFB02": ("Bambu ASA-Aero", "Bambu Lab"),
    "GFB50": ("Bambu ABS-GF", "Bambu Lab"),
    "GFB51": ("Bambu ASA-CF", "Bambu Lab"),
    "GFB60": ("PolyLite ABS", "Polymaker"),
    "GFB61": ("PolyLite ASA", "Polymaker"),
    "GFB98": ("Generic ASA", None),
    "GFB99": ("Generic ABS", None),
    "GFC00": ("Bambu PC", "Bambu Lab"),
    "GFC01": ("Bambu PC FR", "Bambu Lab"),
    "GFC99": ("Generic PC", None),
    "GFG00": ("Bambu PETG Basic", "Bambu Lab"),
    "GFG01": ("Bambu PETG Translucent", "Bambu Lab"),
    "GFG02": ("Bambu PETG HF", "Bambu Lab"),
    "GFG50": ("Bambu PETG-CF", "Bambu Lab"),
    "GFG60": ("PolyLite PETG", "Polymaker"),
    "GFG96": ("Generic PETG HF", None),
    "GFG97": ("Generic PCTG", None),
    "GFG98": ("Generic PETG-CF", None),
    "GFG99": ("Generic PETG", None),
    "GFL00": ("PolyLite PLA", "Polymaker"),
    "GFL01": ("PolyTerra PLA", "Polymaker"),
    "GFL03": ("eSUN PLA+", "eSUN"),
    "GFL04": ("Overture PLA", "Overture"),
    "GFL05": ("Overture Matte PLA", "Overture"),
    "GFL06": ("Fiberon PETG-ESD", "Polymaker"),
    "GFL50": ("Fiberon PA6-CF", "Polymaker"),
    "GFL51": ("Fiberon PA6-GF", "Polymaker"),
    "GFL52": ("Fiberon PA12-CF", "Polymaker"),
    "GFL53": ("Fiberon PA612-CF", "Polymaker"),
    "GFL54": ("Fiberon PET-CF", "Polymaker"),
    "GFL55": ("Fiberon PETG-rCF", "Polymaker"),
    "GFL95": ("Generic PLA High Speed", None),
    "GFL96": ("Generic PLA Silk", None),
    "GFL98": ("Generic PLA-CF", None),
    "GFL99": ("Generic PLA", None),
    "GFN03": ("Bambu PA-CF", "Bambu Lab"),
    "GFN04": ("Bambu PAHT-CF", "Bambu Lab"),
    "GFN05": ("Bambu PA6-CF", "Bambu Lab"),
    "GFN06": ("Bambu PPA-CF", "Bambu Lab"),
    "GFN07": ("Bambu PPA-GF", "Bambu Lab"),
    "GFN08": ("Bambu PA6-GF", "Bambu Lab"),
    "GFN96": ("Generic PPA-GF", None),
    "GFN97": ("Generic PPA-CF", None),
    "GFN98": ("Generic PA-CF", None),
    "GFN99": ("Generic PA", None),
    "GFP95": ("Generic PP-GF", None),
    "GFP96": ("Generic PP-CF", None),
    "GFP97": ("Generic PP", None),
    "GFP98": ("Generic PE-CF", None),
    "GFP99": ("Generic PE", None),
    "GFR98": ("Generic PHA", None),
    "GFR99": ("Generic EVA", None),
    "GFS00": ("Bambu Support W", "Bambu Lab"),
    "GFS01": ("Bambu Support G", "Bambu Lab"),
    "GFS02": ("Bambu Support For PLA", "Bambu Lab"),
    "GFS03": ("Bambu Support For PA/PET", "Bambu Lab"),
    "GFS04": ("Bambu PVA", "Bambu Lab"),
    "GFS05": ("Bambu Support For PLA/PETG", "Bambu Lab"),
    "GFS06": ("Bambu Support for ABS", "Bambu Lab"),
    "GFS97": ("Generic BVOH", None),
    "GFS98": ("Generic HIPS", None),
    "GFS99": ("Generic PVA", None),
    "GFSNL02": ("SUNLU PLA Matte", "SUNLU"),
    "GFSNL03": ("SUNLU PLA+", "SUNLU"),
    "GFSNL04": ("SUNLU PLA+ 2.0", "SUNLU"),
    "GFSNL05": ("SUNLU Silk PLA+", "SUNLU"),
    "GFSNL06": ("SUNLU PLA Marble", "SUNLU"),
    "GFSNL07": ("SUNLU Wood PLA", "SUNLU"),
    "GFSNL08": ("SUNLU PETG", "SUNLU"),
    "GFT01": ("Bambu PET-CF", "Bambu Lab"),
    "GFT02": ("Bambu PPS-CF", "Bambu Lab"),
    "GFT97": ("Generic PPS", None),
    "GFT98": ("Generic PPS-CF", None),
    "GFU00": ("Bambu TPU 95A HF", "Bambu Lab"),
    "GFU01": ("Bambu TPU 95A", "Bambu Lab"),
    "GFU02": ("Bambu TPU for AMS", "Bambu Lab"),
    "GFU03": ("Bambu TPU 90A", "Bambu Lab"),
    "GFU04": ("Bambu TPU 85A", "Bambu Lab"),
    "GFU98": ("Generic TPU for AMS", None),
    "GFU99": ("Generic TPU", None),
}


def lookup_profile(profile_id):
    """Return the configured preset name and vendor for a known filament ID."""
    if not isinstance(profile_id, str):
        return None, None
    return _PROFILES.get(profile_id.strip(), (None, None))


# Studio's get_default_k_n_value, separate from any printer-reported calibration.
# https://github.com/bambulab/BambuStudio/blob/v02.07.01.62/src/slic3r/Utils/CalibUtils.cpp#L54-L80
_STUDIO_K_OVERRIDES = {
    "GFG00": 0.04,
    "GFG01": 0.04,
    "GFG50": 0.04,
    "GFG60": 0.04,
    "GFG97": 0.04,
    "GFG98": 0.04,
    "GFG99": 0.04,
    "GFL06": 0.04,
    "GFL55": 0.04,
    "GFS00": 0.04,
    "GFS02": 0.04,
    "GFU01": 0.25,
    "GFU02": 0.04,
    "GFU03": 0.35,
    "GFU04": 0.65,
    "GFU98": 0.04,
}


def studio_default_k(profile_id):
    """Return Bambu Studio's reference K for a known material preset."""
    if not isinstance(profile_id, str):
        return None
    profile_id = profile_id.strip()
    if profile_id not in _PROFILES:
        return None
    return _STUDIO_K_OVERRIDES.get(profile_id, 0.02)
