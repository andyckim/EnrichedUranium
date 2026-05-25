"""Emit the QATest__c SFDX metadata (object + input fields + one formula field
per matrix spec) from matrix.FUNCTION_SPECS.

Run:  .venv/bin/python -m tools.sweep.generate_testbed
Then: sf project deploy start --target-org devhub --source-dir tools/sweep/testbed

Regenerate + redeploy whenever you add specs to matrix.py — the formula fields
are derived from the matrix, so the test bed never drifts from what the sweep
expects to query.
"""

import os
from xml.sax.saxutils import escape

from . import matrix

_HERE = os.path.dirname(os.path.abspath(__file__))
_DEFAULT_DIR = os.path.join(_HERE, "testbed", "force-app", "main", "default")
_OBJ_DIR = os.path.join(_DEFAULT_DIR, "objects", "QATest__c")
_FIELDS_DIR = os.path.join(_OBJ_DIR, "fields")
_PERMSET_DIR = os.path.join(_DEFAULT_DIR, "permissionsets")
_PERMSET_NAME = "QATest_Access"

# SF formula field return-type → (xml <type>, extra elements)
_RETURN_TYPE_XML = {
    "text":     ("Text", ""),
    "number":   ("Number", "    <precision>18</precision>\n    <scale>6</scale>\n"),
    "checkbox": ("Checkbox", ""),
    "date":     ("Date", ""),
    "datetime": ("DateTime", ""),
}

# Static input fields the formulas read.
_INPUT_FIELDS = {
    "TextField__c":     '    <type>Text</type>\n    <length>255</length>\n',
    "TextField2__c":    '    <type>Text</type>\n    <length>255</length>\n',
    "LongTextField__c": '    <type>LongTextArea</type>\n    <length>32768</length>\n    <visibleLines>3</visibleLines>\n',
    "NumberField__c":   '    <type>Number</type>\n    <precision>18</precision>\n    <scale>6</scale>\n',
    "NumberField2__c":  '    <type>Number</type>\n    <precision>18</precision>\n    <scale>6</scale>\n',
    "DateField__c":     '    <type>Date</type>\n',
    "DateTimeField__c": '    <type>DateTime</type>\n',
    "BooleanField__c":  '    <type>Checkbox</type>\n    <defaultValue>false</defaultValue>\n',
}

_PICKLIST_FIELD = """\
    <type>Picklist</type>
    <valueSet>
        <valueSetDefinition>
            <sorted>false</sorted>
            <value><fullName>A</fullName><default>false</default><label>A</label></value>
            <value><fullName>B</fullName><default>false</default><label>B</label></value>
            <value><fullName>C</fullName><default>false</default><label>C</label></value>
        </valueSetDefinition>
    </valueSet>
"""


def _field_file(api_name, body):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<CustomField xmlns="http://soap.sforce.com/2006/04/metadata">\n'
        f'    <fullName>{api_name}</fullName>\n'
        f'    <label>{api_name[:-3].replace("_", " ")}</label>\n'
        f'    <externalId>false</externalId>\n'
        f'{body}'
        '</CustomField>\n'
    )


def _input_field_files():
    files = {}
    for api, body in _INPUT_FIELDS.items():
        files[api] = _field_file(api, body + "    <required>false</required>\n")
    files["PicklistField__c"] = _field_file("PicklistField__c", _PICKLIST_FIELD + "    <required>false</required>\n")
    return files


def _formula_field_files():
    files = {}
    for spec in matrix.FUNCTION_SPECS:
        type_xml, extra = _RETURN_TYPE_XML[spec.return_type]
        body = (
            f'    <formula>{escape(spec.expression, {chr(34): "&quot;"})}</formula>\n'
            f'    <formulaTreatBlanksAs>BlankAsBlank</formulaTreatBlanksAs>\n'
            f'    <type>{type_xml}</type>\n'
            f'{extra}'
        )
        files[spec.field_api] = _field_file(spec.field_api, body)
    return files


def _permission_set_file():
    """Grant the running user access to QATest__c + all its fields.

    Metadata-deployed custom fields have no FLS by default, so without this the
    fields are invisible in SOQL/describe even to System Administrators. Input
    fields get read+edit; formula fields are read-only (editable=false is
    required — SF rejects editable=true on a formula field)."""
    input_fields = list(_INPUT_FIELDS.keys()) + ["PicklistField__c"]
    formula_fields = [s.field_api for s in matrix.FUNCTION_SPECS]

    perms = []
    for api in sorted(set(input_fields)):
        perms.append(
            f"    <fieldPermissions>\n"
            f"        <field>QATest__c.{api}</field>\n"
            f"        <readable>true</readable>\n"
            f"        <editable>true</editable>\n"
            f"    </fieldPermissions>"
        )
    for api in sorted(set(formula_fields)):
        perms.append(
            f"    <fieldPermissions>\n"
            f"        <field>QATest__c.{api}</field>\n"
            f"        <readable>true</readable>\n"
            f"        <editable>false</editable>\n"
            f"    </fieldPermissions>"
        )

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<PermissionSet xmlns="http://soap.sforce.com/2006/04/metadata">\n'
        '    <label>QATest Access</label>\n'
        '    <hasActivationRequired>false</hasActivationRequired>\n'
        '    <objectPermissions>\n'
        '        <object>QATest__c</object>\n'
        '        <allowRead>true</allowRead>\n'
        '        <allowCreate>true</allowCreate>\n'
        '        <allowEdit>true</allowEdit>\n'
        '        <allowDelete>true</allowDelete>\n'
        '        <viewAllRecords>true</viewAllRecords>\n'
        '        <modifyAllRecords>true</modifyAllRecords>\n'
        '    </objectPermissions>\n'
        + "\n".join(perms) + "\n"
        '</PermissionSet>\n'
    )


def _object_file():
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<CustomObject xmlns="http://soap.sforce.com/2006/04/metadata">\n'
        '    <deploymentStatus>Deployed</deploymentStatus>\n'
        '    <label>QA Test</label>\n'
        '    <pluralLabel>QA Tests</pluralLabel>\n'
        '    <nameField>\n'
        '        <label>QA Test Name</label>\n'
        '        <type>Text</type>\n'
        '    </nameField>\n'
        '    <sharingModel>ReadWrite</sharingModel>\n'
        '</CustomObject>\n'
    )


def main():
    os.makedirs(_FIELDS_DIR, exist_ok=True)
    os.makedirs(_PERMSET_DIR, exist_ok=True)

    with open(os.path.join(_OBJ_DIR, "QATest__c.object-meta.xml"), "w") as f:
        f.write(_object_file())

    all_fields = {**_input_field_files(), **_formula_field_files()}
    for api, content in all_fields.items():
        with open(os.path.join(_FIELDS_DIR, f"{api}.field-meta.xml"), "w") as f:
            f.write(content)

    with open(os.path.join(_PERMSET_DIR, f"{_PERMSET_NAME}.permissionset-meta.xml"), "w") as f:
        f.write(_permission_set_file())

    n_formula = len(_formula_field_files())
    n_input = len(all_fields) - n_formula
    print(f"Generated QATest__c: {n_input} input fields, {n_formula} formula fields, 1 permission set")
    print(f"  → {_OBJ_DIR}")
    print("Deploy with:")
    print("  sf project deploy start --target-org devhub --source-dir tools/sweep/testbed")
    print("Then assign the permission set:")
    print(f"  sf org assign permset --name {_PERMSET_NAME} --target-org devhub")


if __name__ == "__main__":
    main()
