---
name: Blender scene inspection
description: Inspect Blender scenes and report structure, transforms, modifiers, collections, and likely issues.
routes: [inspect, review]
---
# Blender scene inspection

- Start by listing the file, scene, collections, objects, object types, visibility, and active camera.
- Inspect object transforms, dimensions, origins, parent relationships, modifiers, constraints, materials, and animation data relevant to the request.
- Separate facts visible in the file from assumptions. Include object names and units when reporting measurements.
- For scripted inspection, prefer Blender's Python API and read-only operations. Do not save over the supplied `.blend` file.
- Report missing links, unapplied transforms, invalid references, hidden geometry, and likely export issues with evidence.
