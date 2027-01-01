# frozen_string_literal: true
require "time"
require_relative "notify"

module ProductionNotice
  extend self
  D = DiscordNotice
  REPO = "encore-ai-campus/MLO01-FINAL-3TEAM"
  IMAGE = "ghcr.io/#{REPO.downcase}/vip-web@"
  APP = "/apis/argoproj.io/v1alpha1/namespaces/argocd/applications/vip-web"
  DEPLOY = "/apis/apps/v1/namespaces/voc-live/deployments/"
  STATE = "/api/v1/namespaces/voc-live/configmaps/vip-discord-receipt"
  ACCOUNT = "/var/run/secrets/kubernetes.io/serviceaccount"

  def kube(path, patch = nil)
    uri = URI("https://kubernetes.default.svc" + path)
    req = (patch ? Net::HTTP::Patch : Net::HTTP::Get).new(path)
    req["Authorization"] = "Bearer " + File.read("#{ACCOUNT}/token").strip
    if patch
      req["Content-Type"] = "application/merge-patch+json"
      req.body = JSON.generate(patch)
    end
    res = Net::HTTP.start(uri.host, uri.port, nil, nil, nil, nil, use_ssl: true,
                          ca_file: "#{ACCOUNT}/ca.crt", open_timeout: 3, read_timeout: 4) { |c| c.request(req) }
    return {} if !patch && path.start_with?(DEPLOY) && res.code == "404"
    raise D::Error, "배포 상태 조회 또는 기록 실패" unless res.code == "200"
    JSON.parse(res.body)
  end

  def ready_count(dep, name, image)
    spec, status = dep.values_at("spec", "status")
    return unless status && !dep.dig("metadata", "deletionTimestamp")
    return unless status["observedGeneration"] == dep.dig("metadata", "generation")
    n = spec.fetch("replicas")
    return unless n.positive? && %w[replicas updatedReplicas readyReplicas availableReplicas].all? { |k| status[k] == n }
    return unless spec.dig("template", "spec", "containers").any? { |c| c["name"] == name && c["image"] == image }
    "#{n}/#{n} 정상"
  end

  def revision(app)
    s = app.fetch("status")
    op = s["operationState"]
    return unless s.dig("sync","status") == "Synced" && s.dig("health","status") == "Healthy"
    return unless op && op["phase"] == "Succeeded" && op["finishedAt"]
    rev = s.dig("sync","revision")
    return unless rev && rev == op.dig("syncResult","revision")
    D.sha(rev)
  end

  def payload(app, web, worker, recovered: false)
    rev = revision(app)
    return unless rev
    a, b = [web, worker].map { |obj| obj.dig("metadata","annotations") || {} }
    return unless %w[commit amd64 run attempt ci pr].all? { |k| a["delivery.vip/"+k] == b["delivery.vip/"+k] }
    digest = a["delivery.vip/amd64"]
    return unless digest.to_s.match?(/\Asha256:[0-9a-f]{64}\z/)
    w = ready_count(web, "web", IMAGE + digest)
    s = ready_count(worker, "worker", IMAGE + digest)
    return unless w && s
    sha = D.sha(a["delivery.vip/commit"])
    run = D.number(a["delivery.vip/run"])
    attempt = D.number(a["delivery.vip/attempt"])
    pr = a["delivery.vip/pr"]
    op = app.dig("status","operationState")
    # A successful Argo sync can precede the worker's readiness probe.
    finishes = [op.fetch("finishedAt")]
    [web,worker].each do |dep|
      condition = Array(dep.dig("status","conditions")).find do |c|
        c["type"] == "Progressing" && c["reason"] == "NewReplicaSetAvailable"
      end
      finishes << condition.fetch("lastUpdateTime") if condition
    end
    finish = finishes.map { |t| Time.iso8601(t) }.max
    elapsed = (finish - Time.iso8601(op.fetch("startedAt"))).round
    return if elapsed.negative?
    D.card(recovered ? "production_recovered" : "production", REPO, "#{D.github(REPO)}/actions/runs/#{run}/attempts/#{attempt}", {
      "web"=>w, "worker"=>s, "pr"=>pr ? "##{D.number(pr)}" : "기록 없음", "commit"=>sha[0,12],
      "completed"=>finish.getlocal("+09:00").strftime("%m/%d %H:%M:%S"),
      "elapsed"=>"#{elapsed / 60}분 #{elapsed % 60}초", "digest"=>digest[7,12], "gitops"=>rev[0,12],
      "health"=>"Synced · Healthy", "run"=>"##{run} · #{attempt}회차"
    })
  end

  # A normal pull and rolling restart can take several minutes. Track unready
  # time separately from the last confirmed release, including across restarts.
  DELAY = 15 * 60

  def target(app)
    status = app.fetch("status")
    op = status["operationState"] || {}
    desired = status.dig("sync", "revision")
    actual = op.dig("syncResult", "revision") || op.dig("operation", "sync", "revision")
    rev = [desired, actual].find { |v| v.to_s.match?(/\A[0-9a-f]{40}\z/) }
    # Comparison or validation can fail before Argo resolves a Git SHA.
    return ["unresolved", op] if !rev && incident(app, op)
    return unless rev
    # A newly observed desired revision can still have the previous operation.
    current = actual == rev || (actual.to_s.empty? && %w[Failed Error Running].include?(op["phase"]))
    [rev, current ? op : {}]
  end

  def incident(app, op)
    status = app.fetch("status")
    case op["phase"]
    when "Failed" then return "동기화 실패 · Argo CD 작업 내역 확인"
    when "Error" then return "동기화 오류 · Argo CD 작업 내역 확인"
    end
    return "Degraded · 웹과 순화 워커의 복제본 상태 확인" if status.dig("health","status") == "Degraded"
    if Array(status["conditions"]).any? { |c| %w[ComparisonError InvalidSpecError SyncError].include?(c["type"]) }
      return "Argo CD 애플리케이션 설정과 동기화 조건 확인"
    end
    nil
  end

  def receipt(state, data)
    kube(STATE, {"metadata"=>{"resourceVersion"=>state.fetch("metadata").fetch("resourceVersion")},
                 "data"=>data})
  end

  WEB_HOOK = "/apis/batch/v1/namespaces/vip-db-release/jobs/vip-schema-web"
  WEB_PODS = "/api/v1/namespaces/vip-db-release/pods?labelSelector=batch.kubernetes.io%2Fcontroller-uid%3D"

  def failed_presync?(op)
    %w[Failed Error].include?(op["phase"]) && Array(op.dig("syncResult","resources")).any? do |r|
      r.values_at("kind","name","namespace","hookType") == %w[Job vip-schema-web vip-db-release PreSync] &&
        %w[Failed Error].include?(r["hookPhase"])
    end
  end

  # Never forward raw command output, Argo errors, log text or connection details.
  def privilege_summary(message)
    return unless message.is_a?(String) && message.bytesize <= 4096
    doc = JSON.parse(message)
    return unless doc.is_a?(Hash) && doc["vip_preflight"].is_a?(Array)
    lines = []
    doc["vip_preflight"].each do |row|
      next unless row.is_a?(Array) && row.size == 3 && row.all? { |v| v.is_a?(String) }
      version, object, grant = row
      next unless version.match?(/\A(?:V\d{4}|history)\z/)
      next unless object.match?(/\A(?:sql|plpgsql|(?:public|voc|voc_monitor|vip_release|knowledge)(?:\.[a-z][a-z0-9_]{0,62})?)\z/)
      next unless grant.match?(/\A(?:OWNER|EXECUTE|TRIGGER|schema (?:USAGE|CREATE)|language USAGE|existing (?:schema|relation)|(?:SELECT|INSERT|UPDATE)(?: \([a-z][a-z_0-9]*(?:,[a-z][a-z_0-9]*)*\))?)\z/)
      lines << "#{version} #{object} · #{grant}"
    end
    "DB 사전 검사 차단 · #{lines.uniq.join(' / ')}" unless lines.empty?
  rescue JSON::ParserError
    nil
  end

  def presync_detail(op)
    job = kube(WEB_HOOK)
    uid = job.dig("metadata","uid")
    return unless uid.to_s.match?(/\A[0-9a-f-]{36}\z/)
    started = Time.iso8601(op.fetch("startedAt"))
    finished = Time.iso8601(op.fetch("finishedAt"))
    return unless Time.iso8601(job.dig("metadata","creationTimestamp")).between?(started, finished)
    return unless Array(job.dig("status","conditions")).any? { |c| c["type"] == "Failed" && c["status"] == "True" }

    # BeforeHookCreation replaces the Job on retry. Bind the pod to the exact
    # failed Job UID. An earlier rejection may have passed on the last try.
    checks = []
    kube(WEB_PODS + uid).fetch("items").each do |pod|
      next unless Array(pod.dig("metadata","ownerReferences")).any? do |ref|
        ref["controller"] && ref["kind"] == "Job" && ref["uid"] == uid
      end
      created = Time.iso8601(pod.dig("metadata","creationTimestamp"))
      next unless created.between?(started, finished)
      init = Array(pod.dig("status","initContainerStatuses")).find { |c| c["name"] == "preflight" }
      checks << [created, init&.dig("state","terminated")]
    end
    result = checks.max_by(&:first)&.last
    return unless result && result["exitCode"].to_i.positive?
    return unless Time.iso8601(result.fetch("finishedAt")).between?(started, finished)
    privilege_summary(result["message"])
  rescue StandardError
    # A missing Job, expired Pod or denied read must not suppress the failure alert.
    nil
  end

  def alert(rev, reason, deployments, presync: false)
    data = {"stage"=>"Argo CD", "gitops"=>rev[0,12],
            "reason"=>reason || "15분 이상 미완료 · 동기화와 Pod 준비 상태 확인"}
    data["stage"] = "Argo CD PreSync" if presync
    url = if rev == "unresolved"
            data["gitops"] = "리비전 확인 불가"
            "#{D.github(REPO)}/tree/gitops-web-production"
          else
            "#{D.github(REPO)}/commit/#{rev}"
          end
    # Only associate a run when the current sync and both workloads agree.
    if deployments
      a, b = deployments.map { |d| d.dig("metadata","annotations") || {} }
      if %w[commit run attempt pr].all? { |key| a["delivery.vip/"+key] == b["delivery.vip/"+key] }
        run, attempt, sha, pr = a.values_at("delivery.vip/run","delivery.vip/attempt","delivery.vip/commit","delivery.vip/pr")
        if [run, attempt].all? { |v| v.to_s.match?(/\A[1-9]\d{0,19}\z/) } && sha.to_s.match?(/\A[0-9a-f]{40}\z/)
          data["run"] = "##{run} · #{attempt}회차"
          data["commit"] = sha[0,12]
          data["pr"] = "##{pr}" if pr.to_s.match?(/\A[1-9]\d{0,19}\z/)
          url = "#{D.github(REPO)}/actions/runs/#{run}/attempts/#{attempt}"
        end
      end
    end
    D.card(reason ? "production_failure" : "production_delay", REPO, url, data)
  end

  def check(now = Time.now)
    app = kube(APP)
    rev, op = target(app)
    return unless rev
    state = kube(STATE)
    data = state["data"] || {}
    reason = incident(app, op)
    live = revision(app)
    if live && !reason
      return if data["revision"] == rev && !data["alert"] && !data["pending"]
      deployments = [kube(DEPLOY+"web"), kube(DEPLOY+"vip-aws-softening")]
      card = payload(app, *deployments, recovered: !!data["alert"])
      if card
        fresh = kube(APP)
        return unless revision(fresh) == rev && !incident(fresh, fresh.dig("status","operationState"))
        # On first installation record the healthy baseline silently.
        if data["alert"] || (data["revision"] && data["revision"] != rev)
          D.deliver(ENV.fetch("DISCORD_CICD_WEBHOOK_URL").strip, card)
        end
        return receipt(state, {"revision"=>rev,"alert"=>nil,"pending"=>nil,"since"=>nil})
      end
    end

    # A delay can escalate to a failure. Never downgrade an open failure or
    # repeat the same alert on every poll. A new operation can fail again.
    key = "#{rev}/#{op["startedAt"]}"
    since = data["pending"] == key ? data.fetch("since").to_i : now.to_i
    level = reason ? "failure" : "delay"
    mark = "#{key}/#{level}"
    return if [mark, "#{key}/failure"].include?(data["alert"])
    pending = {"pending"=>key, "since"=>since.to_s}
    if !reason && now.to_i - since < DELAY
      return receipt(state, pending) unless data["pending"] == key
      return
    end
    presync = failed_presync?(op)
    detail = presync_detail(op) if presync
    fresh = kube(APP)
    return unless target(fresh) == [rev, op] && incident(fresh, op) == reason && revision(fresh) == live
    D.deliver(ENV.fetch("DISCORD_CICD_WEBHOOK_URL").strip, alert(rev, detail || reason, deployments, presync: presync))
    receipt(state, pending.merge("alert"=>mark))
  end
end

if $PROGRAM_NAME == __FILE__
  loop do
    begin
      ProductionNotice.check
    rescue StandardError => error
      warn "운영 배포 확인 또는 Discord 전송 실패 (#{error.class})"
    end
    sleep 30
  end
end
