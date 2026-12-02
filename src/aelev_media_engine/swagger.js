const root = document.getElementById("swagger-ui")
const scheme = "Bearer"

function postAuth(path, options) {
  return fetch(`${root.dataset.auth}/${path}`, {
    ...options,
    method: "POST",
    mode: "same-origin",
    credentials: "omit",
    cache: "no-store",
    redirect: "error"
  })
}

function mediaEngineAuth({ React }) {
  const { createElement: h, useEffect, useRef, useState } = React
  let expirationTimer

  function Login({ authActions, authSelectors, definitions }) {
    const active = authSelectors.authorized().get(scheme)
    const [error, setError] = useState("")
    const [pending, setPending] = useState(false)
    const inFlight = useRef(null)
    useEffect(() => () => inFlight.current?.abort(), [])

    async function submit(event) {
      event.preventDefault()
      if (inFlight.current) return
      const form = event.currentTarget
      const controller = new AbortController()
      inFlight.current = controller
      setError("")
      setPending(true)
      const signal = controller.signal

      try {
        if (active) {
          const response = await postAuth("logout", {
            headers: { Authorization: `Bearer ${active.get("value")}` },
            signal
          })
          if (!response.ok && response.status !== 401) {
            throw new Error("Не удалось выйти. Попробуйте ещё раз.")
          }
          if (signal.aborted) return
          clearTimeout(expirationTimer)
          authActions.logout([scheme])
        } else {
          const data = Object.fromEntries(new FormData(form))
          form.elements.namedItem("password").value = ""
          const response = await postAuth("token", {
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(data),
            signal
          })
          if (response.status === 401) {
            throw new Error("Недействительные данные входа.")
          }
          if (response.status === 429) {
            throw new Error("Слишком много попыток. Попробуйте через минуту.")
          }
          if (!response.ok) throw new Error("Не удалось войти. Попробуйте ещё раз.")
          const { access_token: token, expires_in: lifetime } = await response.json()
          if (signal.aborted) return
          authActions.authorize({ [scheme]: { schema: definitions.get(scheme).toJS(), value: token } })
          clearTimeout(expirationTimer)
          expirationTimer = setTimeout(() => authActions.logout([scheme]), lifetime * 1000)
        }
        authActions.showDefinitions(false)
      } catch (failure) {
        if (!signal.aborted) {
          setError(failure.constructor === Error ? failure.message : "Не удалось связаться с сервисом.")
        }
      } finally {
        inFlight.current = null
        if (!signal.aborted) setPending(false)
      }
    }

    return h("div", { className: "auth-container" },
      h("form", { method: "post", onSubmit: submit },
        active ? h("p", null, "Вы вошли в Media Engine.") : h("div", { className: "wrapper" },
          h("label", { htmlFor: "aelev-swagger-login" }, "Имя пользователя"),
          h("div", null,
            h("input", {
              id: "aelev-swagger-login", name: "login", type: "text",
              autoComplete: "username", required: true, disabled: pending
            })
          ),
          h("label", { htmlFor: "aelev-swagger-password" }, "Пароль"),
          h("div", null,
            h("input", {
              id: "aelev-swagger-password", name: "password", type: "password",
              autoComplete: "current-password", required: true, disabled: pending
            })
          )
        ),
        error && h("p", { role: "alert" }, error),
        h("div", { className: "auth-btn-wrapper" },
          h("button", { type: "submit", className: "btn modal-btn auth", disabled: pending },
            pending ? "Подождите…" : active ? "Выйти" : "Войти"
          ),
          h("button", { type: "button", className: "btn modal-btn auth btn-done",
            onClick: () => authActions.showDefinitions(false) }, "Закрыть")
        )
      )
    )
  }

  return {
    wrapComponents: {
      auths: (Original) => (props) => props.definitions.has(scheme)
        ? h(Login, props)
        : h(Original, props)
    }
  }
}

SwaggerUIBundle({
  url: root.dataset.openapi,
  dom_id: "#swagger-ui",
  presets: [SwaggerUIBundle.presets.apis, SwaggerUIBundle.SwaggerUIStandalonePreset],
  plugins: [mediaEngineAuth],
  deepLinking: true,
  validatorUrl: null,
  persistAuthorization: false
})
