<#
.SYNOPSIS
    Administración de áreas, canales y agentes del adaptador de Teams.

.DESCRIPTION
    Cargar las funciones en la sesión (requiere Azure CLI con sesión iniciada
    por una cuenta con el rol teams.areas.admin):

        . .\scripts\AgentesTeams.ps1

    Comandos:
        Get-AgentesEquipos   [-Equipo <texto>] [-IncluirPrivados]
                                                              Equipos y canales conocidos por el bot.
                                                              Los privados se omiten: el bot no funciona en ellos.
        Sync-AgentesEquipos  [-TeamId <id>]                   Vuelve a leer los canales desde Teams
        Get-AgentesAreas                                      Resumen de áreas
        Get-AgentesArea      -Area <id>                       Detalle de un área
        Add-AgentesCanal     -Area <id> -Alias <alias> -Canal <nombre> [-Equipo <nombre>]
        Remove-AgentesCanal  -Area <id> -Alias <alias>
        New-AgentesArea      -Area <id> -Nombre <texto> -Canales <nombres> [-Equipo <nombre>]
                             -Agentes <alias> [-Grupos <nombres>] [-Modo any|all]
                                                              Crea un área nueva (sus canales reciben alias <area>_<canal>)
        Get-AgentesCatalogo                                   Agentes del catálogo global y áreas que los usan
        Set-AgentesAgente    -Alias <alias> [-TriggerId agtch_…] [-Nombre <texto>]
                             [-Descripcion <texto>] [-Grupos <nombres u Object IDs>] [-Modo any|all]
                             [-TokenSecret <secreto>]
                                                              Crea o actualiza un agente del catálogo.
                                                              Sus grupos rigen en todas las áreas.
        Remove-AgentesCatalogo -Alias <alias>                 Borra un agente que ninguna área usa
        Add-AgentesAgenteArea  -Area <id> -Alias <alias>      Agrega un agente del catálogo a un área
        Remove-AgentesAgente   -Area <id> -Alias <alias>      Lo quita del área (sigue en el catálogo)
        Enable-AgentesArea / Disable-AgentesArea -Area <id>
        Get-AgentesSolicitudes [-Estado pendiente|aprobada|rechazada|aplicada]
                                                              Solicitudes enviadas con «@Bot solicitar»
        Get-AgentesSolicitud -Id <SOL-…>                      Detalle, personas y comandos sugeridos
        Set-AgentesSolicitud -Id <SOL-…> -Estado aprobada|rechazada|aplicada [-Comentario <texto>]
                                                              Marca el resultado y avisa en el hilo.
                                                              No aplica cambios ni asigna grupos.
        Remove-AgentesMensaje -Enlace <vínculos> [-Simular] [-Confirm:$false]
        Remove-AgentesMensaje -Canal <ID 19:…> -MensajeId <id> [-MensajeRaiz <id>]
                                                              Borra mensajes que el bot publicó en un canal
                                                              (Teams sólo deja borrarlos al propio bot).
                                                              El vínculo se copia en Teams: «…» → «Copiar vínculo».
                                                              Los mensajes enviados desde esta versión registran
                                                              canal y mensaje_id en los logs del adaptador.
                                                              El borrado no se puede deshacer.

    Los grupos se pueden indicar por nombre (r-grpAg-Meta); el script busca su
    Object ID en Entra. Variables opcionales: AGENTES_TEAMS_URL y
    AGENTES_TEAMS_AUDIENCE (por defecto, el ambiente DEV).

.EXAMPLE
    Get-AgentesEquipos -Equipo "Transformación"
    Add-AgentesCanal -Area transformacion-digital -Alias td_ventas -Canal "Ventas"
    Set-AgentesAgente -Alias unyagent -TriggerId agtch_123 -Nombre "UnyAgent" `
        -Grupos r-grpAg-UnyGerencias, r-grpAg-UnyFinReaders
    Add-AgentesAgenteArea -Area finanzas-test -Alias unyagent
#>

$global:AgentesTeamsUrl = if ($env:AGENTES_TEAMS_URL) { $env:AGENTES_TEAMS_URL } else { 'https://app-teams-adapter-dev-clc.azurewebsites.net' }
$global:AgentesTeamsAudience = if ($env:AGENTES_TEAMS_AUDIENCE) { $env:AGENTES_TEAMS_AUDIENCE } else { 'api://ffa8971e-6c21-4c1a-8dd7-f4f74e623ca7' }
$global:AgentesTeamsGuid = '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'

function Get-AgentesToken([string]$Resource) {
    $token = az account get-access-token --resource $Resource --query accessToken -o tsv 2>$null
    if (-not $token) {
        throw "No se obtuvo token para $Resource. Ejecuta 'az login' con tu cuenta de administrador."
    }
    return $token
}

function Invoke-Agentes {
    param([string]$Method, [string]$Path, $Body = $null)
    $headers = @{ Authorization = "Bearer $(Get-AgentesToken $global:AgentesTeamsAudience)" }
    $params = @{ Method = $Method; Uri = "$($global:AgentesTeamsUrl)$Path"; Headers = $headers }
    if ($null -ne $Body) {
        $json = $Body | ConvertTo-Json -Depth 10
        $params.ContentType = 'application/json; charset=utf-8'
        $params.Body = [Text.Encoding]::UTF8.GetBytes($json)
    }
    try {
        # Invoke-WebRequest + decodificación explícita: PowerShell 5.1 lee como
        # Latin-1 las respuestas JSON sin charset y rompe los acentos.
        $response = Invoke-WebRequest @params -UseBasicParsing
        $bytes = $response.RawContentStream.ToArray()
        if ($bytes.Length -eq 0) { return $null }
        return [Text.Encoding]::UTF8.GetString($bytes) | ConvertFrom-Json
    } catch {
        $detail = $_.ErrorDetails.Message
        if ($detail) {
            try { $detail = ($detail | ConvertFrom-Json).error } catch { }
            throw "Error del adaptador: $detail"
        }
        throw
    }
}

function Resolve-AgentesGrupo([string]$Grupo) {
    if ($Grupo -match $global:AgentesTeamsGuid) { return $Grupo.ToLower() }
    $token = Get-AgentesToken 'https://graph.microsoft.com'
    $name = $Grupo.Replace("'", "''")
    $uri = "https://graph.microsoft.com/v1.0/groups?`$filter=displayName eq '$name'&`$select=id,displayName"
    $found = @((Invoke-RestMethod -Uri $uri -Headers @{ Authorization = "Bearer $token" }).value)
    if ($found.Count -ne 1) { throw "Se esperaba un único grupo llamado '$Grupo' y se encontraron $($found.Count)." }
    return $found[0].id
}

function Get-AgentesEquipos {
    param([string]$Equipo = '', [switch]$IncluirPrivados)
    $query = if ($IncluirPrivados) { '?includePrivate=true' } else { '' }
    $teams = (Invoke-Agentes GET "/api/admin/teams$query").teams
    foreach ($t in $teams) {
        if ($Equipo -and $t.teamName -notlike "*$Equipo*") { continue }
        foreach ($c in $t.channels) {
            [pscustomobject]@{
                Equipo         = $t.teamName
                Canal          = $c.channelName
                Tipo           = $c.channelType
                Area           = $c.areaId
                Alias          = $c.alias
                ConversationId = $c.conversationId
            }
        }
    }
}

function Sync-AgentesEquipos {
    param([string]$TeamId = '')
    $body = if ($TeamId) { @{ teamId = $TeamId } } else { @{} }
    (Invoke-Agentes POST '/api/admin/teams/sync' $body).teams |
        ForEach-Object { [pscustomobject]@{ Equipo = $_.teamName; Canales = $_.channels; Eliminados = $_.removed } }
}

function Get-AgentesAreas {
    (Invoke-Agentes GET '/api/admin/areas').areas | ForEach-Object {
        [pscustomobject]@{
            Area       = $_.id
            Nombre     = $_.displayName
            Habilitada = $_.enabled
            Canales    = ($_.channels.alias -join ', ')
            Agentes    = ($_.agents -join ', ')
        }
    }
}

function Get-AgentesArea {
    param([Parameter(Mandatory)][string]$Area)
    Invoke-Agentes GET "/api/admin/areas/$Area"
}

function Add-AgentesCanal {
    param(
        [Parameter(Mandatory)][string]$Area,
        [Parameter(Mandatory)][string]$Alias,
        [Parameter(Mandatory)][string]$Canal,
        [string]$Equipo = ''
    )
    $found_channels = @(Get-AgentesEquipos -Equipo $Equipo | Where-Object { $_.Canal -eq $Canal })
    if ($found_channels.Count -eq 0) {
        throw "No encontré el canal '$Canal'. Revisa Get-AgentesEquipos o ejecuta Sync-AgentesEquipos."
    }
    if ($found_channels.Count -gt 1) {
        throw "Hay $($found_channels.Count) canales llamados '$Canal'. Indica -Equipo: " + (($found_channels.Equipo | Sort-Object -Unique) -join ', ')
    }
    $result = Invoke-Agentes PUT "/api/admin/areas/$Area/channels/$Alias" @{ conversationId = $found_channels[0].ConversationId; displayName = $Canal }
    "Canal '$Canal' ($($found_channels[0].Equipo)) agregado al área $Area como '$Alias'."
    $null = $result
}

function New-AgentesArea {
    param(
        [Parameter(Mandatory)][string]$Area,
        [Parameter(Mandatory)][string]$Nombre,
        [Parameter(Mandatory)][string[]]$Canales,
        [string]$Equipo = '',
        [Parameter(Mandatory)][string[]]$Agentes,
        [string[]]$Grupos = @(),
        [ValidateSet('any', 'all')][string]$Modo = 'any'
    )
    $known = @(Get-AgentesEquipos -Equipo $Equipo)
    $channels = foreach ($name in $Canales) {
        $found = @($known | Where-Object { $_.Canal -eq $name })
        if ($found.Count -ne 1) { throw "Canal '$name': se encontraron $($found.Count). Indica -Equipo o revisa Get-AgentesEquipos." }
        $slug = (($name.ToLower() -replace '[^a-z0-9]+', '_').Trim('_'))
        $prefix = ($Area -replace '-', '_')
        @{ alias = "$($prefix)_$slug"; conversationId = $found[0].ConversationId; displayName = $name }
    }
    $body = @{
        displayName = $Nombre; accessMode = $Modo
        requiredGroups = @($Grupos | ForEach-Object { Resolve-AgentesGrupo $_ })
        channels = @($channels); agents = @($Agentes | ForEach-Object { $_.ToLower() })
        enabled = $true; allowPublishWithoutRequest = $false
    }
    $r = Invoke-Agentes PUT "/api/admin/areas/$Area" $body
    "Área $($r.id) creada. Canales: " + (($r.channels | ForEach-Object { "$($_.alias) ($($_.displayName))" }) -join ', ') + ". Agentes: " + ($r.agents -join ', ')
}

function Remove-AgentesCanal {
    param([Parameter(Mandatory)][string]$Area, [Parameter(Mandatory)][string]$Alias)
    $null = Invoke-Agentes DELETE "/api/admin/areas/$Area/channels/$Alias"
    "Canal '$Alias' quitado del área $Area."
}

function Get-AgentesCatalogo {
    (Invoke-Agentes GET '/api/admin/agents').agents | ForEach-Object {
        [pscustomobject]@{
            Alias     = $_.alias
            Nombre    = $_.displayName
            Modo      = $_.accessMode
            Grupos    = ($_.requiredGroups -join ', ')
            Areas     = ($_.usedBy -join ', ')
            TriggerId = $_.triggerId
        }
    }
}

function Set-AgentesAgente {
    param(
        [Parameter(Mandatory)][string]$Alias,
        [string]$TriggerId,
        [string]$Nombre,
        [string]$Descripcion,
        [string[]]$Grupos,
        [ValidateSet('any', 'all')][string]$Modo,
        [string]$TokenSecret
    )
    # Parte de la definición vigente: sólo cambian los campos indicados.
    $current = $null
    try { $current = Invoke-Agentes GET "/api/admin/agents/$Alias" } catch { }
    $body = @{}
    if ($current) {
        $body = @{
            displayName = $current.displayName; description = $current.description
            triggerId = $current.triggerId; tokenSecret = $current.tokenSecret
            accessMode = $current.accessMode; requiredGroups = @($current.requiredGroups)
        }
    }
    if ($PSBoundParameters.ContainsKey('TriggerId'))   { $body.triggerId = $TriggerId }
    if ($PSBoundParameters.ContainsKey('Nombre'))      { $body.displayName = $Nombre }
    if ($PSBoundParameters.ContainsKey('Descripcion')) { $body.description = $Descripcion }
    if ($PSBoundParameters.ContainsKey('Modo'))        { $body.accessMode = $Modo }
    if ($PSBoundParameters.ContainsKey('TokenSecret')) { $body.tokenSecret = $TokenSecret }
    if ($PSBoundParameters.ContainsKey('Grupos')) {
        $body.requiredGroups = @($Grupos | ForEach-Object { Resolve-AgentesGrupo $_ })
    }
    $agent = Invoke-Agentes PUT "/api/admin/agents/$Alias" $body
    [pscustomobject]@{
        Alias     = $agent.alias
        Nombre    = $agent.displayName
        TriggerId = $agent.triggerId
        Modo      = $agent.accessMode
        Grupos    = ($agent.requiredGroups -join ', ')
        Areas     = ($agent.usedBy -join ', ')
    }
}

function Remove-AgentesCatalogo {
    param([Parameter(Mandatory)][string]$Alias)
    $null = Invoke-Agentes DELETE "/api/admin/agents/$Alias"
    "Agente '$Alias' eliminado del catálogo."
}

function Add-AgentesAgenteArea {
    param([Parameter(Mandatory)][string]$Area, [Parameter(Mandatory)][string]$Alias)
    $result = Invoke-Agentes PUT "/api/admin/areas/$Area/agents/$Alias" @{}
    "Agente '$Alias' agregado al área $Area. Agentes: " + ($result.agents -join ', ')
}

function Remove-AgentesAgente {
    param([Parameter(Mandatory)][string]$Area, [Parameter(Mandatory)][string]$Alias)
    $null = Invoke-Agentes DELETE "/api/admin/areas/$Area/agents/$Alias"
    "Agente '$Alias' quitado del área $Area."
}

function Enable-AgentesArea {
    param([Parameter(Mandatory)][string]$Area)
    $null = Invoke-Agentes POST "/api/admin/areas/$Area/enable"
    "Área $Area habilitada."
}

function Disable-AgentesArea {
    param([Parameter(Mandatory)][string]$Area)
    $null = Invoke-Agentes POST "/api/admin/areas/$Area/disable"
    "Área $Area deshabilitada."
}

function Get-AgentesSolicitudes {
    param([ValidateSet('', 'pendiente', 'aprobada', 'rechazada', 'aplicada')][string]$Estado = 'pendiente')
    $query = if ($Estado) { "?status=$Estado" } else { '' }
    (Invoke-Agentes GET "/api/admin/requests$query").requests | ForEach-Object {
        [pscustomobject]@{
            Id          = $_.id
            Estado      = $_.status
            Tipo        = $_.tipoTexto
            Area        = if ($_.areaId) { $_.areaId } else { "nueva: $($_.nuevaArea)" }
            Solicitante = $_.requesterName
            Fecha       = $_.createdAt
        }
    }
}

function Get-AgentesSolicitud {
    param([Parameter(Mandatory)][string]$Id)
    $r = Invoke-Agentes GET "/api/admin/requests/$Id"
    $token = Get-AgentesToken 'https://graph.microsoft.com'
    $people = @($r.people | ForEach-Object {
        try {
            (Invoke-RestMethod -Headers @{ Authorization = "Bearer $token" } -Uri "https://graph.microsoft.com/v1.0/users/$_`?`$select=userPrincipalName").userPrincipalName
        } catch { $_ }
    })
    "Solicitud   : $($r.id) ($($r.status))"
    "Tipo        : $($r.tipoTexto)"
    "Área        : " + $(if ($r.areaId) { $r.areaId } else { "nueva: $($r.nuevaArea)" })
    "Equipo      : $($r.teamName)"
    "Canales     : " + (($r.channels | ForEach-Object { $_.name }) -join ', ')
    "Agentes     : " + ($r.agents -join ', ')
    "Personas    : " + ($people -join ', ')
    "Solicitante : $($r.requesterName)"
    "Motivo      : $($r.justificacion)"
    ''
    'Comandos sugeridos (revisar antes de ejecutar; los grupos se asignan manualmente):'
    $team = if ($r.teamName) { " -Equipo '$($r.teamName)'" } else { '' }
    $canales = ($r.channels | ForEach-Object { "'$($_.name)'" }) -join ', '
    if (-not $r.areaId) {
        $slug = (($r.nuevaArea.ToLower() -replace '[^a-z0-9]+', '-').Trim('-'))
        $agentes = if ($r.agents) { ($r.agents -join ', ') } else { '<alias>' }
        "  New-AgentesArea -Area $slug -Nombre '$($r.nuevaArea)' -Canales $canales$team -Agentes $agentes -Grupos <grupo-del-area>"
    } else {
        foreach ($c in $r.channels) {
            "  Add-AgentesCanal -Area $($r.areaId) -Alias <alias> -Canal '$($c.name)'$team"
        }
        foreach ($a in $r.agents) { "  Add-AgentesAgenteArea -Area $($r.areaId) -Alias $a" }
    }
    if ($people.Count) {
        $groups = @()
        $catalog = @{}
        (Invoke-Agentes GET '/api/admin/agents').agents | ForEach-Object { $catalog[$_.alias] = $_ }
        if ($r.areaId) {
            $area = Get-AgentesArea -Area $r.areaId
            $groups += $area.requiredGroups
            $aliases = if ($r.agents) { $r.agents } else { $area.agents }
        } else {
            $aliases = $r.agents
        }
        foreach ($a in $aliases) { if ($catalog[$a]) { $groups += $catalog[$a].requiredGroups } }
        $names = @($groups | Where-Object { $_ } | Select-Object -Unique | ForEach-Object {
            try { (Invoke-RestMethod -Headers @{ Authorization = "Bearer $token" } -Uri "https://graph.microsoft.com/v1.0/groups/$_`?`$select=displayName").displayName } catch { $_ }
        })
        if (-not $r.areaId) { $names += '<grupo del área nueva>' }
        "  Grupos que necesitarán: " + ($names -join ', ')
        '  (asignar a las personas manualmente en Entra, según corresponda)'
    }
    "  Set-AgentesSolicitud -Id $($r.id) -Estado aplicada -Comentario '...'"
}

function Set-AgentesSolicitud {
    param(
        [Parameter(Mandatory)][string]$Id,
        [Parameter(Mandatory)][ValidateSet('aprobada', 'rechazada', 'aplicada')][string]$Estado,
        [string]$Comentario = ''
    )
    $r = Invoke-Agentes POST "/api/admin/requests/$Id/review" @{ status = $Estado; comment = $Comentario }
    "Solicitud $($r.id): $($r.status)." + $(if ($r.notified) { ' Aviso enviado en el hilo de Teams.' } else { ' No se pudo avisar en Teams.' })
}

function Remove-AgentesMensaje {
    [CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High', DefaultParameterSetName = 'Enlace')]
    param(
        [Parameter(Mandatory, ParameterSetName = 'Enlace', ValueFromPipeline)][string[]]$Enlace,
        [Parameter(Mandatory, ParameterSetName = 'Id')][string]$Canal,
        [Parameter(Mandatory, ParameterSetName = 'Id')][string]$MensajeId,
        [Parameter(ParameterSetName = 'Id')][string]$MensajeRaiz = '',
        [switch]$Simular
    )
    process {
        $cuerpos = if ($PSCmdlet.ParameterSetName -eq 'Enlace') {
            $Enlace | ForEach-Object { @{ link = $_ } }
        } else {
            , @{ channelId = $Canal; messageId = $MensajeId; parentMessageId = $MensajeRaiz }
        }
        foreach ($cuerpo in $cuerpos) {
            # Primero identifica el mensaje sin borrarlo, para mostrar equipo y canal al confirmar.
            $info = Invoke-Agentes POST '/api/admin/messages/delete' ($cuerpo + @{ dryRun = $true })
            $tipo = if ($info.isReply) { "respuesta del hilo $($info.parentMessageId)" } else { 'publicación' }
            $destino = "$($info.teamName) / $($info.channelName): mensaje $($info.messageId) ($tipo)"
            if ($Simular) { "Simulación: se borraría $destino"; continue }
            if (-not $PSCmdlet.ShouldProcess($destino, 'Borrar mensaje del bot (no se puede deshacer)')) { continue }
            try {
                $r = Invoke-Agentes POST '/api/admin/messages/delete' $cuerpo
                "Borrado: $destino"
            } catch {
                Write-Warning "No se borró $destino. $($_.Exception.Message)"
            }
        }
    }
}
