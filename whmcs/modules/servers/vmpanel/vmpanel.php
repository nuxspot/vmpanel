<?php
/**
 * VMPanel — módulo de aprovisionamiento para WHMCS.
 *
 * Servidor (Configuración → Servidores):
 *   Nombre de host: dominio del panel (p. ej. panel.ejemplo.com)  ·  Seguro (SSL): sí
 *   Hash de acceso: una clave de API de un ADMINISTRADOR del panel (Mi cuenta → Claves de API),
 *                   a ser posible limitada a la IP de este WHMCS.
 * Producto → Configuración del módulo: plan, sistema operativo por defecto, nodo (opcional), IPv6.
 * Opción configurable opcional «Sistema operativo»: valores «ID|Nombre» (ID de la plantilla del panel).
 */

if (!defined('WHMCS')) {
    die('Acceso directo no permitido');
}

use WHMCS\Database\Capsule;

const VMPANEL_FIELD = 'VM ID';  // campo personalizado del servicio donde se guarda el ID de la VM

function vmpanel_MetaData()
{
    return [
        'DisplayName' => 'VMPanel (KVM)',
        'APIVersion' => '1.1',
        'RequiresServer' => true,
        'DefaultNonSSLPort' => '80',
        'DefaultSSLPort' => '443',
        'ServiceSingleSignOnLabel' => 'Abrir en el panel',
    ];
}

function vmpanel_ConfigOptions()
{
    return [
        'plan' => ['FriendlyName' => 'Plan', 'Type' => 'text', 'Size' => '10', 'Loader' => 'vmpanel_LoaderPlans',
                   'SimpleMode' => true, 'Description' => 'ID del plan en VMPanel'],
        'template' => ['FriendlyName' => 'Sistema operativo por defecto', 'Type' => 'text', 'Size' => '10',
                       'Loader' => 'vmpanel_LoaderTemplates', 'SimpleMode' => true,
                       'Description' => 'ID de la plantilla (si el cliente no elige con la opción configurable «Sistema operativo»)'],
        'node' => ['FriendlyName' => 'Nodo', 'Type' => 'text', 'Size' => '10', 'Loader' => 'vmpanel_LoaderNodes',
                   'SimpleMode' => true, 'Description' => 'Vacío = el panel elige el nodo con más recursos libres'],
        'ipv6' => ['FriendlyName' => 'Asignar IPv6', 'Type' => 'yesno', 'Default' => 'on', 'SimpleMode' => true,
                   'Description' => 'Si hay un pool IPv6 compatible'],
    ];
}

// ---------------------------------------------------------------- API
function vmpanel_baseUrl(array $params): string
{
    $host = trim($params['serverhostname'] ?: $params['serverip']);
    if ($host === '') {
        throw new Exception('El servidor no tiene nombre de host');
    }
    $scheme = !empty($params['serversecure']) ? 'https' : 'http';
    $port = !empty($params['serverport']) ? ':' . (int) $params['serverport'] : '';
    if (($scheme === 'https' && $port === ':443') || ($scheme === 'http' && $port === ':80')) {
        $port = '';
    }
    return "{$scheme}://{$host}{$port}";
}

function vmpanel_api(array $params, string $method, string $path, ?array $body = null)
{
    $key = trim($params['serveraccesshash'] ?: $params['serverpassword']);
    $url = vmpanel_baseUrl($params) . "/api{$path}";

    $ch = curl_init($url);
    $headers = ['Authorization: Bearer ' . $key, 'Accept: application/json'];
    curl_setopt_array($ch, [
        CURLOPT_CUSTOMREQUEST => $method,
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_TIMEOUT => 120,
        CURLOPT_CONNECTTIMEOUT => 15,
        CURLOPT_SSL_VERIFYPEER => true,
        CURLOPT_SSL_VERIFYHOST => 2,
    ]);
    if ($body !== null) {
        $headers[] = 'Content-Type: application/json';
        curl_setopt($ch, CURLOPT_POSTFIELDS, json_encode($body));
    }
    curl_setopt($ch, CURLOPT_HTTPHEADER, $headers);
    $raw = curl_exec($ch);
    $err = curl_error($ch);
    $code = (int) curl_getinfo($ch, CURLINFO_HTTP_CODE);
    curl_close($ch);

    $data = is_string($raw) ? json_decode($raw, true) : null;
    // en el log de módulos de WHMCS nunca deben aparecer la clave ni contraseñas (ni las que devuelve el panel)
    $secrets = array_filter([$key, $params['password'] ?? '', $body['password'] ?? '',
                             is_array($data) ? ($data['password'] ?? '') : '']);
    $mask = function ($v) use (&$mask, $secrets) {
        if (is_array($v)) {
            foreach ($v as $k => $x) {
                $v[$k] = in_array($k, ['password', 'key'], true) && is_string($x) ? '***' : $mask($x);
            }
            return $v;
        }
        return is_string($v) ? str_replace($secrets, '***', $v) : $v;
    };
    if (function_exists('logModuleCall')) {
        logModuleCall('vmpanel', "$method $path", $mask($body), $mask((string) $raw), $mask($data), array_values($secrets));
    }
    if ($raw === false) {
        throw new Exception("No se pudo conectar con el panel ($url): $err");
    }
    if ($code < 200 || $code >= 300) {
        $detail = is_array($data) && isset($data['detail']) ? $data['detail'] : substr((string) $raw, 0, 300);
        if (is_array($detail)) {
            $detail = isset($detail['errors']) ? implode('; ', $detail['errors'])
                : implode('; ', array_map(function ($d) { return ($d['loc'][count($d['loc']) - 1] ?? '') . ': ' . ($d['msg'] ?? ''); }, $detail));
        }
        throw new Exception("VMPanel ($code): $detail");
    }
    return $data;
}

function vmpanel_vmId(array $params): int
{
    $id = 0;
    if (isset($params['model'])) {
        $id = (int) $params['model']->serviceProperties->get(VMPANEL_FIELD);
    }
    if (!$id && isset($params['customfields'][VMPANEL_FIELD])) {
        $id = (int) $params['customfields'][VMPANEL_FIELD];
    }
    if (!$id) {
        throw new Exception('Este servicio no tiene VM asociada en VMPanel');
    }
    return $id;
}

function vmpanel_run(callable $fn)
{
    try {
        $r = $fn();
        return $r === null ? 'success' : $r;
    } catch (Exception $e) {
        return $e->getMessage();
    }
}

function vmpanel_hostname(array $params): string
{
    $h = strtolower(trim((string) ($params['domain'] ?? '')));
    $h = preg_replace('/[^a-z0-9.-]+/', '-', $h);
    $h = trim($h, '.-');
    if ($h === '' || !preg_match('/^[a-z0-9]/', $h)) {
        $h = 'vps' . (int) $params['serviceid'];
    }
    return substr($h, 0, 253);
}

function vmpanel_templateId(array $params): int
{
    foreach (['Sistema operativo', 'Operating System', 'OS'] as $name) {
        if (!empty($params['configoptions'][$name])) {
            return (int) explode('|', (string) $params['configoptions'][$name])[0];
        }
    }
    return (int) $params['configoption2'];
}

/** Opción configurable «IPs adicionales» (cantidad o desplegable «N|texto»); null = las del plan. */
function vmpanel_extraIps(array $params)
{
    foreach (['IPs adicionales', 'Additional IPs', 'Extra IPs'] as $name) {
        if (isset($params['configoptions'][$name]) && $params['configoptions'][$name] !== '') {
            return max(0, (int) explode('|', (string) $params['configoptions'][$name])[0]);
        }
    }
    return null;
}

/** Todas las IPs de la VM menos la IPv4 principal (para «IPs asignadas» de WHMCS). */
function vmpanel_otherIps(array $vm): string
{
    $out = [];
    foreach ($vm['ip_list'] ?? [] as $ip) {
        if (!($ip['primary'] && (int) $ip['family'] === 4)) {
            $out[] = $ip['address'];
        }
    }
    if (!$out && !empty($vm['ipv6'])) {
        $out[] = $vm['ipv6'];  // paneles anteriores sin ip_list
    }
    return implode("\n", $out);
}

function vmpanel_panelUser(array $params): int
{
    $email = strtolower(trim($params['clientsdetails']['email']));
    $found = vmpanel_api($params, 'GET', '/admin/users?email=' . rawurlencode($email));
    if (!empty($found)) {
        if (!empty($found[0]['is_admin'])) {
            throw new Exception("El email $email pertenece a un administrador del panel: no se le asignan VMs de clientes");
        }
        return (int) $found[0]['id'];
    }
    // contraseña aleatoria: el cliente entra desde WHMCS («Abrir en el panel») o la cambia en el panel
    $u = vmpanel_api($params, 'POST', '/admin/users', [
        'email' => $email, 'password' => bin2hex(random_bytes(16)), 'is_admin' => false, 'max_vms' => 100,
    ]);
    return (int) $u['id'];
}

// ---------------------------------------------------------------- ciclo de vida
/** Día del mes de la próxima fecha de vencimiento del servicio (o de su alta); null si no tiene (gratuito). */
function vmpanel_billingDay(array $params)
{
    if (!isset($params['model'])) {
        return null;
    }
    foreach (['nextduedate', 'regdate'] as $field) {
        $value = (string) ($params['model']->$field ?? '');
        if ($value !== '' && strpos($value, '0000-00-00') !== 0) {
            $ts = strtotime($value);
            if ($ts !== false) {
                return (int) date('j', $ts);
            }
        }
    }
    return null;
}

function vmpanel_CreateAccount(array $params)
{
    return vmpanel_run(function () use ($params) {
        if (isset($params['model']) && (int) $params['model']->serviceProperties->get(VMPANEL_FIELD)) {
            throw new Exception('El servicio ya tiene una VM (termínala antes de volver a crearla)');
        }
        $password = (string) ($params['password'] ?? '');
        if (strlen($password) < 8) {
            $password = bin2hex(random_bytes(8));
        }
        $body = [
            'hostname' => vmpanel_hostname($params),
            'user_id' => vmpanel_panelUser($params),
            'plan_id' => (int) $params['configoption1'],
            'template_id' => vmpanel_templateId($params),
            'assign_ipv6' => ($params['configoption4'] ?? '') === 'on',
            'password' => $password,
            'external_id' => 'whmcs-' . (int) $params['serviceid'],
        ];
        if ((int) $params['configoption3']) {
            $body['node_id'] = (int) $params['configoption3'];
        }
        $extra = vmpanel_extraIps($params);
        if ($extra !== null) {
            $body['extra_ipv4'] = $extra;
        }
        $billingDay = vmpanel_billingDay($params);
        if ($billingDay) {
            $body['billing_day'] = $billingDay;  // el tráfico se reinicia el mismo día que se factura
        }
        if (!empty($params['customfields']['SSH key'])) {
            $body['ssh_key'] = $params['customfields']['SSH key'];
        }
        $r = vmpanel_api($params, 'POST', '/admin/vms', $body);
        $vm = $r['vm'];
        if (isset($params['model'])) {
            $params['model']->serviceProperties->save([VMPANEL_FIELD => $vm['id']]);
            $model = $params['model'];
            $model->dedicatedip = (string) ($vm['ipv4'] ?? '');
            $model->assignedips = vmpanel_otherIps($vm);
            $model->username = 'root';
            $model->password = encrypt($password);
            $model->save();
        }
        return null;
    });
}

function vmpanel_SuspendAccount(array $params)
{
    return vmpanel_run(function () use ($params) {
        vmpanel_api($params, 'POST', '/admin/vms/' . vmpanel_vmId($params) . '/suspend');
    });
}

function vmpanel_UnsuspendAccount(array $params)
{
    return vmpanel_run(function () use ($params) {
        $id = vmpanel_vmId($params);
        vmpanel_api($params, 'POST', "/admin/vms/$id/unsuspend");
        try {
            vmpanel_api($params, 'POST', "/vms/$id/action", ['action' => 'start']);
        } catch (Exception $e) {
            // reactivada aunque no haya podido arrancar: el cliente puede encenderla
        }
    });
}

function vmpanel_TerminateAccount(array $params)
{
    return vmpanel_run(function () use ($params) {
        try {
            $id = vmpanel_vmId($params);
        } catch (Exception $e) {
            return null;  // nada que borrar
        }
        try {
            vmpanel_api($params, 'DELETE', "/admin/vms/$id");
        } catch (Exception $e) {
            if (strpos($e->getMessage(), '(404)') === false) {
                throw $e;
            }
        }
        if (isset($params['model'])) {
            $params['model']->serviceProperties->save([VMPANEL_FIELD => '']);
        }
    });
}

function vmpanel_ChangePackage(array $params)
{
    return vmpanel_run(function () use ($params) {
        vmpanel_api($params, 'POST', '/admin/vms/' . vmpanel_vmId($params) . '/resize',
            ['plan_id' => (int) $params['configoption1']]);
    });
}

function vmpanel_ChangePassword(array $params)
{
    return vmpanel_run(function () use ($params) {
        vmpanel_api($params, 'POST', '/vms/' . vmpanel_vmId($params) . '/password', ['password' => $params['password']]);
    });
}

function vmpanel_TestConnection(array $params)
{
    try {
        $me = vmpanel_api($params, 'GET', '/me');
        if (empty($me['is_admin'])) {
            return ['success' => false, 'error' => 'La clave de API no es de un administrador del panel'];
        }
        vmpanel_api($params, 'GET', '/admin/plans');
        return ['success' => true, 'error' => ''];
    } catch (Exception $e) {
        return ['success' => false, 'error' => $e->getMessage()];
    }
}

// ---------------------------------------------------------------- acciones de energía
function vmpanel_power(array $params, string $action)
{
    return vmpanel_run(function () use ($params, $action) {
        vmpanel_api($params, 'POST', '/vms/' . vmpanel_vmId($params) . '/action', ['action' => $action]);
    });
}

function vmpanel_start(array $params) { return vmpanel_power($params, 'start'); }
function vmpanel_shutdown(array $params) { return vmpanel_power($params, 'shutdown'); }
function vmpanel_reboot(array $params) { return vmpanel_power($params, 'reboot'); }
function vmpanel_stop(array $params) { return vmpanel_power($params, 'stop'); }

function vmpanel_ClientAreaCustomButtonArray()
{
    return ['Encender' => 'start', 'Reiniciar' => 'reboot', 'Apagar' => 'shutdown'];
}

function vmpanel_AdminCustomButtonArray()
{
    return ['Encender' => 'start', 'Reiniciar' => 'reboot', 'Apagar' => 'shutdown', 'Forzar apagado' => 'stop'];
}

// ---------------------------------------------------------------- acceso directo y área de cliente
function vmpanel_sso(array $params, bool $withVm)
{
    $id = vmpanel_vmId($params);
    $vm = vmpanel_api($params, 'GET', "/vms/$id");
    $r = vmpanel_api($params, 'POST', '/admin/users/' . (int) $vm['user_id'] . '/sso' . ($withVm ? "?vm_id=$id" : ''));
    return vmpanel_baseUrl($params) . $r['path'];
}

function vmpanel_ServiceSingleSignOn(array $params)
{
    try {
        return ['success' => true, 'redirectTo' => vmpanel_sso($params, true)];
    } catch (Exception $e) {
        return ['success' => false, 'errorMsg' => $e->getMessage()];
    }
}

function vmpanel_ClientArea(array $params)
{
    try {
        $id = vmpanel_vmId($params);
        $vm = vmpanel_api($params, 'GET', "/vms/$id?sync=true");
        $traffic = null;
        try {
            $traffic = vmpanel_api($params, 'GET', "/vms/$id/traffic");
        } catch (Exception $e) {
        }
        $gb = function ($b) { return round($b / 1073741824, 1); };
        return [
            'templatefile' => 'templates/clientarea',
            'vars' => [
                'vm' => $vm,
                'status' => $vm['suspended'] ? 'suspended' : $vm['status'],
                'trafficUsedGb' => $traffic ? $gb($traffic['used']) : null,
                'trafficLimitGb' => $traffic && $traffic['limit'] ? $gb($traffic['limit']) : null,
                'trafficPercent' => $traffic['percent'] ?? null,
                'serviceid' => $params['serviceid'],
            ],
        ];
    } catch (Exception $e) {
        return ['templatefile' => 'templates/error', 'vars' => ['error' => $e->getMessage()]];
    }
}

function vmpanel_AdminServicesTabFields(array $params)
{
    try {
        $id = vmpanel_vmId($params);
        $vm = vmpanel_api($params, 'GET', "/vms/$id?sync=true");
        $h = function ($s) { return htmlspecialchars((string) $s, ENT_QUOTES); };
        return [
            'VMPanel' => "VM #{$h($id)} · <b>{$h($vm['hostname'])}</b> · {$h($vm['status'])}"
                . ($vm['suspended'] ? ' (suspendida)' : '') . " · nodo {$h($vm['node'])}",
            'Recursos' => "{$h($vm['vcpus'])} vCPU · {$h($vm['ram_mb'])} MB · {$h($vm['disk_gb'])} GB · plan {$h($vm['plan'])}",
            'IPs' => $h(implode(', ', $vm['ips'])),
        ];
    } catch (Exception $e) {
        return ['VMPanel' => htmlspecialchars($e->getMessage(), ENT_QUOTES)];
    }
}

// ---------------------------------------------------------------- consumo (tarea diaria de WHMCS)
function vmpanel_UsageUpdate(array $params)
{
    try {
        $traffic = vmpanel_api($params, 'GET', '/admin/traffic');
        $vms = vmpanel_api($params, 'GET', '/vms?all=true');
    } catch (Exception $e) {
        return $e->getMessage();
    }
    $byId = [];
    foreach ($traffic['items'] as $t) {
        $byId[$t['id']] = $t;
    }
    foreach ($vms as $vm) {
        if (empty($vm['external_id']) || strpos($vm['external_id'], 'whmcs-') !== 0) {
            continue;
        }
        $serviceId = (int) substr($vm['external_id'], 6);
        $t = $byId[$vm['id']] ?? null;
        Capsule::table('tblhosting')->where('id', $serviceId)->where('server', $params['serverid'])->update([
            'diskusage' => 0,
            'disklimit' => (int) $vm['disk_gb'] * 1024,
            'bwusage' => $t ? (int) round($t['used'] / 1048576) : 0,
            'bwlimit' => $t && $t['limit'] ? (int) round($t['limit'] / 1048576) : 0,
            'lastupdate' => Capsule::raw('now()'),
        ]);
    }
    return 'success';
}

// ---------------------------------------------------------------- cargadores de opciones (desplegables)
function vmpanel_loader(array $params, string $path, callable $label)
{
    $out = [];
    foreach (vmpanel_api($params, 'GET', $path) as $item) {
        $out[$item['id']] = $label($item);
    }
    return $out;
}

function vmpanel_LoaderPlans(array $params)
{
    return vmpanel_loader($params, '/admin/plans', function ($p) {
        return "{$p['name']} — {$p['vcpus']} vCPU, {$p['ram_mb']} MB, {$p['disk_gb']} GB";
    });
}

function vmpanel_LoaderTemplates(array $params)
{
    return vmpanel_loader($params, '/templates', function ($t) { return $t['name']; });
}

function vmpanel_LoaderNodes(array $params)
{
    return ['' => 'Automático'] + vmpanel_loader($params, '/admin/nodes', function ($n) { return $n['name']; });
}
