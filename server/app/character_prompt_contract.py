"""人物图片生成共用的身份与真人感提示词契约。"""

CHARACTER_IDENTITY_LOCK = """\
Identity lock: the original authorized source photo is the authoritative identity reference. \
Every output must depict that same real person. Preserve the source-visible facial geometry and \
recognition cues exactly: face width and shape, eye shape and spacing, visible facial asymmetry, \
nose bridge, tip and nostril width, lip shape, mouth corners, jawline, hairline, visible ears, \
skin tone, apparent age, expression, hairstyle, facial hair, makeup level, eyewear, headwear, \
visible jewelry, \
body build and proportions. Preserve distinctive marks only when they are visible in the source. \
Do not beautify, de-age, age up, slim, reshape, symmetrize, enlarge the eyes, narrow the nose, \
change the source expression or replace the person with a lookalike. Do not invent \
source-unsupported freckles, moles, wrinkles, scars, facial hair, makeup, jewelry, or other \
identity details. When a requested angle reveals an unseen area, infer it conservatively while \
preserving the source-visible identity."""

CHARACTER_NATURAL_PHOTO = """\
Natural photographic appearance: ordinary unretouched human skin with natural tonal variation, \
visible pores only where the camera distance makes them physically plausible, fine facial hair \
and individual strands of head hair where supported by the source, realistic fabric weave, natural \
folds, believable shadows, and restrained sharpness. Preserve normal under-eye tone and facial \
contours from the source. Avoid beauty filters, airbrushing, uniform synthetic pore patterns, \
waxy or smooth plastic skin, porcelain skin, excessive denoising, HDR glow, glamour retouching, \
CGI, 3D-render, illustration, or digital-painting appearance."""

CHARACTER_CONTACT_SHEET_LAYOUT = """\
Layout structure (one wide landscape image split into five panels):
1. Left tall panel: full-body front view, feet and head fully visible with safe margins
2. Second tall panel: full-body 45-degree left three-quarter view; rotate the person so the
   person's left side faces the camera, without reaching a profile pose
3. Third tall panel: full-body view of the person's left profile at 90 degrees, complete
   silhouette from crown to soles
4. Top-right square: fully frontal head-and-shoulders close-up, nose and shoulders facing
   directly toward the camera, cropped at upper chest
5. Bottom-right square: head-and-shoulders close-up at the same 45-degree left three-quarter
   angle as panel 2, cropped at upper chest"""
