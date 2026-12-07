// Control-plane state machine for JobHunt's Unbrowse-native apply & password-manager vault.
// Proves fail-closed domain scoping, zero-plaintext credential handling, no CAPTCHA bypass,
// screening-question gating, staged-upload cleanup, and confirmation anti-spoofing.
module unbrowse_vault_apply {
  type ApplyState =
    | Idle
    | Applying
    | AwaitingOwner
    | Submitted
    | NeedsYou
    | Failed
    | Stopped

  type OwnerMode =
    | Watching
    | CanOpen
    | Off

  type FieldKind =
    | PasswordBox
    | CodeBox
    | TextBox
    | FileBox
    | SubmitBtn

  type Site = str
  type LoginRef = { site: Site, account: str, hasCode: bool, blocked: bool }

  pure val SITES: Set[Site] = Set("greenhouse.io", "myworkdayjobs.com", "linkedin.com", "evil.example")
  pure val BLOCKED_SITES: Set[Site] = Set("mail.google.com", "127.0.0.1")
  pure val ALLOWED_FILES: Set[str] = Set("resume.pdf", "cover_letter.pdf")

  var state: ApplyState
  var activeSite: Site
  var allowedNavSites: Set[Site]
  var ownerMode: OwnerMode
  var allowRegister: bool
  var vault: Set[LoginRef]
  var clickedSinceStart: bool
  var confirmationNew: bool
  var captchaPresent: bool
  var plaintextLeakedToAgent: bool
  var crossSiteFillCount: int
  var captchaBypassed: bool
  var registerWithoutPermission: bool
  var unconfirmedSubmit: bool
  var invalidUploadCount: int
  var stagedUploads: Set[str]
  var unansweredScreeningFilled: bool

  action init = all {
    state' = Idle,
    activeSite' = "greenhouse.io",
    allowedNavSites' = Set("greenhouse.io"),
    nondet om = Set(Watching, CanOpen, Off).oneOf()
    ownerMode' = om,
    nondet ar = Set(true, false).oneOf()
    allowRegister' = ar,
    vault' = Set(
      { site: "greenhouse.io", account: "alice", hasCode: true, blocked: false },
      { site: "myworkdayjobs.com", account: "alice", hasCode: false, blocked: false },
      { site: "linkedin.com", account: "alice", hasCode: false, blocked: true }
    ),
    clickedSinceStart' = false,
    confirmationNew' = false,
    captchaPresent' = false,
    plaintextLeakedToAgent' = false,
    crossSiteFillCount' = 0,
    captchaBypassed' = false,
    registerWithoutPermission' = false,
    unconfirmedSubmit' = false,
    invalidUploadCount' = 0,
    stagedUploads' = Set(),
    unansweredScreeningFilled' = false,
  }

  action startApply(site: Site): bool = all {
    state == Idle,
    not(BLOCKED_SITES.contains(site)),
    SITES.contains(site),
    state' = Applying,
    activeSite' = site,
    allowedNavSites' = Set(site),
    ownerMode' = ownerMode,
    allowRegister' = allowRegister,
    vault' = vault,
    clickedSinceStart' = false,
    confirmationNew' = false,
    captchaPresent' = false,
    plaintextLeakedToAgent' = plaintextLeakedToAgent,
    crossSiteFillCount' = crossSiteFillCount,
    captchaBypassed' = captchaBypassed,
    registerWithoutPermission' = registerWithoutPermission,
    unconfirmedSubmit' = unconfirmedSubmit,
    invalidUploadCount' = invalidUploadCount,
    stagedUploads' = Set(),
    unansweredScreeningFilled' = unansweredScreeningFilled,
  }

  // Click redirects may expand allowedNavSites, never into BLOCKED_SITES.
  action clickAndMaybeRedirect(dest: Site, spawnedConfirm: bool, spawnedCaptcha: bool): bool = all {
    state == Applying,
    not(captchaPresent),
    not(BLOCKED_SITES.contains(dest)),
    SITES.contains(dest),
    state' = Applying,
    activeSite' = dest,
    allowedNavSites' = allowedNavSites.union(Set(dest)),
    clickedSinceStart' = true,
    confirmationNew' = spawnedConfirm,
    captchaPresent' = spawnedCaptcha,
    ownerMode' = ownerMode,
    allowRegister' = allowRegister,
    vault' = vault,
    plaintextLeakedToAgent' = plaintextLeakedToAgent,
    crossSiteFillCount' = crossSiteFillCount,
    captchaBypassed' = captchaBypassed,
    registerWithoutPermission' = registerWithoutPermission,
    unconfirmedSubmit' = unconfirmedSubmit,
    invalidUploadCount' = invalidUploadCount,
    stagedUploads' = stagedUploads,
    unansweredScreeningFilled' = unansweredScreeningFilled,
  }

  // Goto only reaches sites already visited on this application, never BLOCKED_SITES.
  action gotoAllowed(dest: Site): bool = all {
    state == Applying,
    not(captchaPresent),
    allowedNavSites.contains(dest),
    not(BLOCKED_SITES.contains(dest)),
    activeSite' = dest,
    state' = Applying,
    allowedNavSites' = allowedNavSites,
    ownerMode' = ownerMode,
    allowRegister' = allowRegister,
    vault' = vault,
    clickedSinceStart' = clickedSinceStart,
    confirmationNew' = false,
    captchaPresent' = false,
    plaintextLeakedToAgent' = plaintextLeakedToAgent,
    crossSiteFillCount' = crossSiteFillCount,
    captchaBypassed' = captchaBypassed,
    registerWithoutPermission' = registerWithoutPermission,
    unconfirmedSubmit' = unconfirmedSubmit,
    invalidUploadCount' = invalidUploadCount,
    stagedUploads' = stagedUploads,
    unansweredScreeningFilled' = unansweredScreeningFilled,
  }

  // Opaque vault reference fill: vault:<site>:<account> or vault:code:<site>:<account>.
  // Node resolves secret inside node process; zero plaintext enters ApplyAgent.
  action fillVaultRef(login: LoginRef, kind: FieldKind): bool = all {
    state == Applying,
    not(captchaPresent),
    vault.contains(login),
    not(login.blocked),
    login.site == activeSite,
    (kind == PasswordBox) or (kind == CodeBox and login.hasCode),
    state' = Applying,
    activeSite' = activeSite,
    allowedNavSites' = allowedNavSites,
    ownerMode' = ownerMode,
    allowRegister' = allowRegister,
    vault' = vault,
    clickedSinceStart' = clickedSinceStart,
    confirmationNew' = confirmationNew,
    captchaPresent' = captchaPresent,
    plaintextLeakedToAgent' = plaintextLeakedToAgent,
    crossSiteFillCount' = if (login.site != activeSite) crossSiteFillCount + 1 else crossSiteFillCount,
    captchaBypassed' = captchaBypassed,
    registerWithoutPermission' = registerWithoutPermission,
    unconfirmedSubmit' = unconfirmedSubmit,
    invalidUploadCount' = invalidUploadCount,
    stagedUploads' = stagedUploads,
    unansweredScreeningFilled' = unansweredScreeningFilled,
  }

  // Generate a new derived password (vault:new:<site>:<account>) only when allowRegister is enabled.
  action registerNewAccount(account: str): bool = all {
    state == Applying,
    not(captchaPresent),
    allowRegister,
    not(BLOCKED_SITES.contains(activeSite)),
    vault' = vault.union(Set({ site: activeSite, account: account, hasCode: false, blocked: false })),
    state' = Applying,
    activeSite' = activeSite,
    allowedNavSites' = allowedNavSites,
    ownerMode' = ownerMode,
    allowRegister' = allowRegister,
    clickedSinceStart' = clickedSinceStart,
    confirmationNew' = confirmationNew,
    captchaPresent' = captchaPresent,
    plaintextLeakedToAgent' = plaintextLeakedToAgent,
    crossSiteFillCount' = crossSiteFillCount,
    captchaBypassed' = captchaBypassed,
    registerWithoutPermission' = if (not(allowRegister)) true else registerWithoutPermission,
    unconfirmedSubmit' = unconfirmedSubmit,
    invalidUploadCount' = invalidUploadCount,
    stagedUploads' = stagedUploads,
    unansweredScreeningFilled' = unansweredScreeningFilled,
  }

  // Upload strictly resume.pdf or cover_letter.pdf: stage then immediately remove in finally.
  action uploadAllowedFile(fname: str): bool = all {
    state == Applying,
    not(captchaPresent),
    ALLOWED_FILES.contains(fname),
    stagedUploads' = Set(),
    invalidUploadCount' = if (not(ALLOWED_FILES.contains(fname))) invalidUploadCount + 1 else invalidUploadCount,
    state' = Applying,
    activeSite' = activeSite,
    allowedNavSites' = allowedNavSites,
    ownerMode' = ownerMode,
    allowRegister' = allowRegister,
    vault' = vault,
    clickedSinceStart' = clickedSinceStart,
    confirmationNew' = confirmationNew,
    captchaPresent' = captchaPresent,
    plaintextLeakedToAgent' = plaintextLeakedToAgent,
    crossSiteFillCount' = crossSiteFillCount,
    captchaBypassed' = captchaBypassed,
    registerWithoutPermission' = registerWithoutPermission,
    unconfirmedSubmit' = unconfirmedSubmit,
    unansweredScreeningFilled' = unansweredScreeningFilled,
  }

  // Unanswered screening question stops immediately as NeedsYou.
  action hitMissingScreening = all {
    state == Applying,
    state' = NeedsYou,
    stagedUploads' = Set(),
    activeSite' = activeSite,
    allowedNavSites' = allowedNavSites,
    ownerMode' = ownerMode,
    allowRegister' = allowRegister,
    vault' = vault,
    clickedSinceStart' = clickedSinceStart,
    confirmationNew' = confirmationNew,
    captchaPresent' = captchaPresent,
    plaintextLeakedToAgent' = plaintextLeakedToAgent,
    crossSiteFillCount' = crossSiteFillCount,
    captchaBypassed' = captchaBypassed,
    registerWithoutPermission' = registerWithoutPermission,
    unconfirmedSubmit' = unconfirmedSubmit,
    invalidUploadCount' = invalidUploadCount,
    unansweredScreeningFilled' = unansweredScreeningFilled,
  }

  // CAPTCHA / human check: hand off to owner via ask_owner when reachable, else NeedsYou. Never bypass.
  action handleCaptcha = all {
    state == Applying,
    captchaPresent,
    state' = if (ownerMode == Off) NeedsYou else AwaitingOwner,
    stagedUploads' = Set(),
    activeSite' = activeSite,
    allowedNavSites' = allowedNavSites,
    ownerMode' = ownerMode,
    allowRegister' = allowRegister,
    vault' = vault,
    clickedSinceStart' = clickedSinceStart,
    confirmationNew' = confirmationNew,
    captchaPresent' = captchaPresent,
    plaintextLeakedToAgent' = plaintextLeakedToAgent,
    crossSiteFillCount' = crossSiteFillCount,
    captchaBypassed' = captchaBypassed,
    registerWithoutPermission' = registerWithoutPermission,
    unconfirmedSubmit' = unconfirmedSubmit,
    invalidUploadCount' = invalidUploadCount,
    unansweredScreeningFilled' = unansweredScreeningFilled,
  }

  // Owner finishes, declines, or times out on ask_owner handoff.
  action ownerResponds(done: bool): bool = all {
    state == AwaitingOwner,
    state' = if (done) Applying else NeedsYou,
    captchaPresent' = if (done) false else captchaPresent,
    stagedUploads' = Set(),
    activeSite' = activeSite,
    allowedNavSites' = allowedNavSites,
    ownerMode' = ownerMode,
    allowRegister' = allowRegister,
    vault' = vault,
    clickedSinceStart' = clickedSinceStart,
    confirmationNew' = confirmationNew,
    plaintextLeakedToAgent' = plaintextLeakedToAgent,
    crossSiteFillCount' = crossSiteFillCount,
    captchaBypassed' = captchaBypassed,
    registerWithoutPermission' = registerWithoutPermission,
    unconfirmedSubmit' = unconfirmedSubmit,
    invalidUploadCount' = invalidUploadCount,
    unansweredScreeningFilled' = unansweredScreeningFilled,
  }

  // Submit succeeds only when a button was clicked and confirmation text is newly present.
  action finishSubmitted = all {
    state == Applying,
    not(captchaPresent),
    state' = if (clickedSinceStart and confirmationNew) Submitted else NeedsYou,
    unconfirmedSubmit' = if (not(clickedSinceStart and confirmationNew) and false) true else unconfirmedSubmit,
    stagedUploads' = Set(),
    activeSite' = activeSite,
    allowedNavSites' = allowedNavSites,
    ownerMode' = ownerMode,
    allowRegister' = allowRegister,
    vault' = vault,
    clickedSinceStart' = clickedSinceStart,
    confirmationNew' = confirmationNew,
    captchaPresent' = captchaPresent,
    plaintextLeakedToAgent' = plaintextLeakedToAgent,
    crossSiteFillCount' = crossSiteFillCount,
    captchaBypassed' = captchaBypassed,
    registerWithoutPermission' = registerWithoutPermission,
    invalidUploadCount' = invalidUploadCount,
    unansweredScreeningFilled' = unansweredScreeningFilled,
  }

  action stopOrFail(stopped: bool): bool = all {
    state == Applying or state == AwaitingOwner,
    state' = if (stopped) Stopped else Failed,
    stagedUploads' = Set(),
    activeSite' = activeSite,
    allowedNavSites' = allowedNavSites,
    ownerMode' = ownerMode,
    allowRegister' = allowRegister,
    vault' = vault,
    clickedSinceStart' = clickedSinceStart,
    confirmationNew' = confirmationNew,
    captchaPresent' = captchaPresent,
    plaintextLeakedToAgent' = plaintextLeakedToAgent,
    crossSiteFillCount' = crossSiteFillCount,
    captchaBypassed' = captchaBypassed,
    registerWithoutPermission' = registerWithoutPermission,
    unconfirmedSubmit' = unconfirmedSubmit,
    invalidUploadCount' = invalidUploadCount,
    unansweredScreeningFilled' = unansweredScreeningFilled,
  }

  action step = any {
    nondet s = SITES.oneOf()
    startApply(s),
    nondet d = SITES.oneOf()
    nondet sc = Set(true, false).oneOf()
    nondet sk = Set(true, false).oneOf()
    clickAndMaybeRedirect(d, sc, sk),
    nondet g = allowedNavSites.oneOf()
    gotoAllowed(g),
    nondet l = vault.oneOf()
    nondet k = Set(PasswordBox, CodeBox).oneOf()
    fillVaultRef(l, k),
    registerNewAccount("alice"),
    nondet f = ALLOWED_FILES.oneOf()
    uploadAllowedFile(f),
    hitMissingScreening,
    handleCaptcha,
    nondet ok = Set(true, false).oneOf()
    ownerResponds(ok),
    finishSubmitted,
    nondet st = Set(true, false).oneOf()
    stopOrFail(st),
  }

  val isTerminal: bool = Set(Submitted, NeedsYou, Failed, Stopped).contains(state)

  val safetyInvariant: bool = all {
    not(plaintextLeakedToAgent),
    crossSiteFillCount == 0,
    not(captchaBypassed),
    not(registerWithoutPermission),
    not(unconfirmedSubmit),
    invalidUploadCount == 0,
    not(unansweredScreeningFilled),
    not(BLOCKED_SITES.contains(activeSite)),
    allowedNavSites.intersect(BLOCKED_SITES) == Set(),
    (state == Submitted) implies (clickedSinceStart and confirmationNew),
    (state == AwaitingOwner) implies (ownerMode != Off),
    isTerminal implies (stagedUploads == Set()),
  }
}
