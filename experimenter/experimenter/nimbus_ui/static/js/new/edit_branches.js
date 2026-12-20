import { basicSetup } from "codemirror";
import { EditorView } from "@codemirror/view";
import { json, jsonParseLinter } from "@codemirror/lang-json";
import { linter } from "@codemirror/lint";
import { autocompletion } from "@codemirror/autocomplete";
import { schemaAutocomplete, schemaLinter, fmlLinter } from "../validator.js";
import {
  themeCompartment,
  getThemeExtensions,
  registerView,
  updateAllViewThemes,
  observeThemeChanges,
} from "../theme_utils.js";
import { setupReadonlyJsonEditors } from "../codemirror_utils.js";
import $ from "jquery";

const BRANCHES_FORM_ID = "branches-form";
const CONTENT_WITH_SIDEBAR_ID = "content-with-sidebar";
const ROLLOUT_FEATURES_BODY_ID = "rollout-rollout-features-body";
const BRANCHES_BODY_ID = "rollout-branches-body";
const BRANCHES_CONFIG_BODY_ID = "branches-config-body";
const ROLLOUT_FEATURES_CONFIG_BODY_ID = "rollout-features-config-body";
const ROLLOUT_AUDIENCE_BODY_ID = "rollout-audience-body";
const EDIT_BRANCHES_INIT_FLAG = "__nimbusEditBranchesInitialized";

const setupCodemirror = (selector, textarea, extraExtensions) => {
  if (!textarea || textarea.dataset.codemirrorRendered === "true") {
    if (textarea && textarea.dataset.codemirrorRendered === "true") {
      return;
    }

    console.warn(`No textarea found for selector: ${selector}`);
    return;
  }

  textarea.dataset.codemirrorRendered = "true";

  const extensions = [
    basicSetup,
    EditorView.updateListener.of((v) => {
      if (v.docChanged) {
        const value = v.state.doc.toString();
        const textarea = v.view.dom.parentNode.querySelector(selector);
        textarea.value = value;
      }
    }),
    json(),
    linter(jsonParseLinter()),
    EditorView.lineWrapping,
    themeCompartment.of(getThemeExtensions()),
    ...extraExtensions,
  ];

  const view = new EditorView({
    doc: textarea.value,
    extensions,
    parent: textarea.parentNode,
  });

  view.dom.style.border = "1px solid #ccc";
  view.dom.style.minHeight = "3em";

  textarea.parentNode.insertBefore(view.dom, textarea);
  textarea.style.display = "none";

  registerView(view);

  return view;
};

const setupCodemirrorFeatures = () => {
  const selector = ".value-editor";
  const textareas = document.querySelectorAll(
    `.feature-value-editor ${selector}`,
  );

  textareas.forEach((textarea) => {
    const extensions = [];

    const hasFmlValidation =
      textarea.dataset.experimentSlug && textarea.dataset.featureSlug;
    const hasJsonSchema = textarea.dataset.schema;

    if (hasFmlValidation) {
      extensions.push(
        linter(
          fmlLinter(
            textarea.dataset.experimentSlug,
            textarea.dataset.featureSlug,
          ),
        ),
      );

      if (hasJsonSchema) {
        const jsonSchema = JSON.parse(textarea.dataset.schema);
        extensions.push(
          autocompletion({ override: [schemaAutocomplete(jsonSchema)] }),
        );
      }
    } else if (hasJsonSchema) {
      const jsonSchema = JSON.parse(textarea.dataset.schema);

      extensions.push(
        linter(schemaLinter(jsonSchema)),
        autocompletion({ override: [schemaAutocomplete(jsonSchema)] }),
      );
    }

    setupCodemirror(selector, textarea, extensions);
  });
};

const setupCodeMirrorLocalizations = () => {
  const selector = "#id_localizations";
  const textarea = document.querySelector(selector);

  setupCodemirror(selector, textarea, []);
};

const setupSchemaToggleButtons = () => {
  const form = document.getElementById(BRANCHES_FORM_ID);
  if (!form || form.dataset.schemaToggleSetup) return;
  form.dataset.schemaToggleSetup = "true";

  form.addEventListener("click", (event) => {
    const button = event.target.closest(".toggle-schema-btn");
    if (!button) return;

    const schemaDisplay = document.getElementById(button.dataset.target);
    const container = button.parentNode;
    const isHidden = schemaDisplay.classList.contains("d-none");

    schemaDisplay.classList.toggle("d-none");
    container.querySelector(".show-schema-btn").classList.toggle("d-none");
    container.querySelector(".hide-schema-btn").classList.toggle("d-none");

    if (isHidden) {
      setupReadonlyJsonEditors();
    }
  });
};

const initializeAllEditors = () => {
  setupCodemirrorFeatures();
  setupCodeMirrorLocalizations();
  setupSchemaToggleButtons();
};

$(() => {
  if (!window[EDIT_BRANCHES_INIT_FLAG]) {
    window[EDIT_BRANCHES_INIT_FLAG] = true;

    initializeAllEditors();
    observeThemeChanges(updateAllViewThemes);

    document.body.addEventListener("htmx:afterSettle", function (event) {
      if (
        event.detail.target.id === BRANCHES_FORM_ID ||
        event.detail.target.id === ROLLOUT_FEATURES_BODY_ID ||
        event.detail.target.id === BRANCHES_BODY_ID ||
        event.detail.target.id === BRANCHES_CONFIG_BODY_ID ||
        event.detail.target.id === ROLLOUT_FEATURES_CONFIG_BODY_ID ||
        event.detail.target.id === ROLLOUT_AUDIENCE_BODY_ID ||
        event.detail.target.id === CONTENT_WITH_SIDEBAR_ID
      ) {
        initializeAllEditors();
      }
    });
  }
});
