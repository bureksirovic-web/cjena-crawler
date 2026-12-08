# Keep pytest from collecting the geocoder's data directories (issue #177).
# ops/geocoder/data holds the 193 MB Geofabrik PBF and ops/geocoder/pgdata
# holds the Nominatim postgres cluster — both are root-owned runtime data,
# not test code. testpaths includes "ops", so pytest would otherwise try to
# stat/collect into them and fail with PermissionError (the pgdata dir is
# mode 700, owned by the container's postgres user).
collect_ignore = ["data", "pgdata"]
