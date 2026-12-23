// Base materials and variants from https://3dfilamentprofiles.com/materials (2026-12-23).
// The editor provides its own Other option and accepts custom entries.
const FILAMENT_BASES = [
    "ABA", "ABS", "ABS+", "APLA", "ASA", "ASA+", "BVOH", "CoPA", "CPE", "HIPS", "HT-PLA", "MABS", "PA6",
    "PA12", "PA612", "PA (Nylon)", "PAHT", "PBT", "PC", "PC-ABS", "PC-PBT", "PCL", "PCTG", "PE", "PEBA",
    "PEEK", "PEI", "PEKK", "PET", "PETG", "PETG+", "PHA", "PIPG", "PLA", "PLA+/Pro", "PMMA", "POM",
    "PP", "PPA", "PPS", "PPSU", "PSU", "PVA", "PVB", "PVDF", "SAN", "SBS", "SMP", "TPE", "TPR", "TPU",
];

const FILAMENT_VARIANTS = [
    "Adura", "Aero", "Air", "Antibacterial", "Basic", "Blend", "Blend HT LCF", "Build", "CF",
    "Chameleon", "CMYK", "Coffee", "Color Change (Temp)", "Color Change (UV)", "Conductive", "Crystal",
    "Dynamic", "Easy", "EasyFil", "ECO", "Ecofil", "Economy", "ESD", "Essentials", "Everfil",
    "EVO-X Reforzado", "EVO-X Translucido", "EVO-X Ultra Speed", "Extrafill", "F",
    "Fast Gradient Matte", "Flexible", "Fluorescent", "Foaming", "FR", "Galaxy", "GF", "GF10", "GF20",
    "GF30", "Glitter", "Glow", "Gradient", "Gradient Matte", "Gradient Twinkling", "HDPE", "HF",
    "High Gloss", "High Speed", "High Speed 2.0", "High Speed CF", "High Speed Marble",
    "High Speed Matte", "High Strength", "HR 85A", "HS Silk Dual", "HT", "Ingeo 3D700", "Ingeo 3D850",
    "Ingeo 3D870", "Kevlar", "Lite", "Luminous Rainbow", "LW", "Magic", "Magnetite 40%", "Marble",
    "Matte", "Matte Dual", "Matte Rainbow", "Matte Tri-Color", "Max", "Meta", "Metal", "MetalFil",
    "Metallic", "Mineral", "Multicolor", "Neon", "nGen", "ONE", "Palette", "Panchroma CoPE",
    "Panchroma Gradient", "Panchroma Gradient Matte", "Panchroma Luminous", "Panchroma Marble",
    "Panchroma Matte", "Panchroma Neon", "Panchroma Satin", "Panchroma Silk", "PanChroma Standard",
    "Panchroma Starlight", "Pastel", "Pastello", "Polyflex", "PolyLite", "PolyMax", "PolyMide",
    "PolySmooth", "PolySonic", "PolyTerra", "PolyWood", "Premium", "Pro", "PTFE", "Pure", "Quantum",
    "Rainbow", "Rapid", "Recycled", "ReFill", "Roamr Air 85A", "Rock", "Shimmer", "Silk", "Silk Dual",
    "Silk Magic", "Silk Multi-Color", "Silk Mystic", "Silk Quad", "Silk Rainbow", "Silk Triple",
    "Silk+", "Silk-Like", "Smart", "Sparkle", "Special", "StoneFil", "Super", "Super Tough", "Support",
    "Support - Soluble", "Techfil", "Textura", "Textura Flare", "Tough", "Tough+", "Translucent",
    "Transparent", "Twinkling", "Ultra", "V0", "Vibrant", "Volcano", "Wood", "X-PLA", "X-Strong",
    "XPETG", "2.0", "40D", "55D", "60A", "60D", "64D", "65A", "66", "68D (For AMS)", "70A", "72D",
    "75A", "75D", "77D", "80A", "82A", "83A", "85A", "87A", "90A", "93A", "95A", "95A HF/High Speed",
    "95A Matte", "98A", "275", "1010", "9085", "9085 CF",
];

// Common printer presets and shortcuts supplement the source list.
const FILAMENT_MATERIALS = [
    ...FILAMENT_BASES,
    "ABS-CF", "ABS-GF", "ASA-CF", "ASA Aero", "EVA", "PA", "PA-CF", "PA-GF", "PA6-CF", "PA6-GF",
    "PA12-CF", "PA612-CF", "PAHT-CF", "PC-FR", "PE-CF", "PET-CF", "PETG-CF", "PETG-GF", "PETG-ESD",
    "PETG-HF", "PLA+", "PLA Pro", "PLA Basic", "PLA-CF", "PLA Matte", "PLA Silk", "PLA Silk+",
    "PLA High Speed", "PLA Tough", "PLA Wood", "PP-CF", "PP-GF", "PPA-CF", "PPA-GF", "PPS-CF",
    "TPU 85A", "TPU 95A", "TPU 98A",
].sort((a, b) => a.localeCompare(b, 'en'));
