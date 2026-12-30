"""The two contact fields a patient may read, for one clinic at a time."""

SQL = """
SET LOCAL ROLE clinic_resolver;
CREATE FUNCTION clinic_app.clinic_public_contact(requested_clinic uuid)
RETURNS TABLE(contact_phone text,contact_email text)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path=pg_catalog,clinic_app,pg_temp AS $f$
 SELECT latest.contact_phone::text,latest.contact_email::text
 FROM (SELECT c.contact_phone,c.contact_email
   FROM clinic_app.identity_clinicconfiguration c
   WHERE c.clinic_id=CASE WHEN requested_clinic IS NULL
     THEN (SELECT s.clinic_id FROM clinic_app.current_patient_authority(NULL) s)
     ELSE (SELECT requested_clinic WHERE EXISTS(
       SELECT 1 FROM clinic_app.crm_publicbookingprofile p
       WHERE p.clinic_id=requested_clinic AND p.active)) END
   ORDER BY c.version DESC LIMIT 1) latest
 WHERE latest.contact_phone<>'' OR latest.contact_email<>''
$f$;
REVOKE ALL ON FUNCTION clinic_app.clinic_public_contact(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION clinic_app.clinic_public_contact(uuid) TO clinic_app;
RESET ROLE;
"""

REVERSE_SQL = """
SET LOCAL ROLE clinic_resolver;
DROP FUNCTION clinic_app.clinic_public_contact(uuid);
RESET ROLE;
"""
