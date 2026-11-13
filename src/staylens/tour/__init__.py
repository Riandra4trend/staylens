"""Virtual tours: drafting a tour from a lead, image reprojection and the static site builder.

``draft`` turns a lead into a ``TourConfig``; ``reproject`` holds the geometry of scene images
(a flat photo becomes the part of the sphere it covers) and their ffmpeg rendering; ``build``
assembles the site a visitor opens: the prebuilt viewer, ``tour.json`` and the scene images.
Nothing is imported here, so using the pure geometry never loads the HTTP client or ffmpeg
helpers.
"""
