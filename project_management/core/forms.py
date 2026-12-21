# core/forms.py
from django import forms

STATUS_CHOICES = [
    ('Planned', 'Planned'), ('Active', 'Active'), ('Completed', 'Completed'), ('On Hold', 'On Hold')
]

class ProjectForm(forms.Form):
    name = forms.CharField(max_length=255, required=True, widget=forms.TextInput(attrs={"class":"form-control"}))
    description = forms.CharField(required=False, widget=forms.Textarea(attrs={"class":"form-control", "rows":4}))
    start_date = forms.DateField(required=False, widget=forms.DateInput(attrs={"type":"date","class":"form-control"}))
    tentative_end_date = forms.DateField(required=False, widget=forms.DateInput(attrs={"type":"date","class":"form-control"}))
    status = forms.ChoiceField(choices=STATUS_CHOICES, widget=forms.Select(attrs={"class":"form-control"}))
    employee_id = forms.ChoiceField(required=False, widget=forms.Select(attrs={"class":"form-control"}), label="Assign Employee")

class SubprojectForm(forms.Form):
    name = forms.CharField(max_length=255, required=True, widget=forms.TextInput(attrs={"class":"form-control"}))
    description = forms.CharField(required=False, widget=forms.Textarea(attrs={"class":"form-control", "rows":3}))


class TaskPropertiesForm(forms.Form):
    project_id = forms.ChoiceField(label="Project", widget=forms.Select(attrs={"class": "tl-select"}))
    subproject_id = forms.ChoiceField(
        label="Subproject",
        required=False,
        widget=forms.Select(attrs={"class": "tl-select"}),
        error_messages={"invalid_choice": "Choose a subproject that belongs to the selected project."},
    )
    assigned_to = forms.ChoiceField(
        label="Assignee", required=False, widget=forms.Select(attrs={"class": "tl-select"})
    )

    def __init__(self, *, task, projects, subprojects, members, teams, tenant_wide, data=None):
        current_assignment = f"{task['assigned_type']}:{task['assigned_to']}" if task['assigned_to'] else ""
        initial = {
            "project_id": str(task["project_id"] or ""),
            "subproject_id": str(task["subproject_id"] or ""),
            "assigned_to": current_assignment,
        }
        if data is not None:
            data = data.copy()
            data.setdefault("project_id", initial["project_id"])
            data.setdefault("assigned_to", initial["assigned_to"])
            same_project = data["project_id"] == initial["project_id"]
            data.setdefault("subproject_id", initial["subproject_id"] if same_project else "")

        super().__init__(data=data, initial=initial)

        project_choices = [(str(project["id"]), project["name"]) for project in projects]
        if initial["project_id"] and initial["project_id"] not in dict(project_choices):
            project_choices.append((initial["project_id"], "Current project (unavailable)"))
        if tenant_wide:
            project_choices.insert(0, ("", "No project"))
            self.fields["project_id"].required = False
        self.fields["project_id"].choices = project_choices

        self.subprojects = subprojects
        project_value = self["project_id"].value()
        subproject_choices = [
            (str(subproject["id"]), subproject["name"])
            for subproject in subprojects if str(subproject["project_id"]) == project_value
        ]
        if (project_value == initial["project_id"] and initial["subproject_id"]
                and initial["subproject_id"] not in dict(subproject_choices)):
            subproject_choices.append((initial["subproject_id"], "Current subproject (unavailable)"))
        self.fields["subproject_id"].choices = [("", "No subproject"), *subproject_choices]

        member_choices = [
            (f"member:{member['id']}", f"{member['first_name']} {member['last_name']} ({member['email']})")
            for member in members
        ]
        team_choices = [(f"team:{team['id']}", team["name"]) for team in teams]
        assignee_choices = [("", "Unassigned"), ("Members", member_choices), ("Teams", team_choices)]
        if current_assignment and current_assignment not in dict(member_choices + team_choices):
            assignee_choices.append((current_assignment, "Current assignee (unavailable)"))
        self.fields["assigned_to"].choices = assignee_choices

    def updates(self):
        """Return validated database fields for the changed properties."""
        updates = {}
        if "project_id" in self.changed_data or "subproject_id" in self.changed_data:
            # Write the project and subproject together even if only one changed.
            updates["project_id"] = int(self.cleaned_data["project_id"] or 0) or None
            updates["subproject_id"] = int(self.cleaned_data["subproject_id"] or 0) or None
        if "assigned_to" in self.changed_data:
            assigned_type, _, assigned_to = self.cleaned_data["assigned_to"].partition(":")
            updates["assigned_type"] = assigned_type or None
            updates["assigned_to"] = int(assigned_to or 0) or None
        return updates
