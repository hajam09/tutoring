(() => {
    const roleField = document.getElementById("id_role");
    const dateOfBirthGroup = document.querySelector("[data-role-dependent='STUDENT']");
    const dateOfBirthField = document.getElementById("id_date_of_birth");

    if (!roleField || !dateOfBirthGroup || !dateOfBirthField) {
        return;
    }

    const updateDateOfBirth = () => {
        const isStudent = roleField.value === "STUDENT";
        dateOfBirthGroup.hidden = !isStudent;
        dateOfBirthField.required = isStudent;
    };

    roleField.addEventListener("change", updateDateOfBirth);
    updateDateOfBirth();
})();
