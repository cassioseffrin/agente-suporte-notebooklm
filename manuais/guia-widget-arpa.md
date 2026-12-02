`ARPA · CANAL ABERTO BITRIX24` 

**Guia do Widget ARPA** 

Como incorporar o chat de atendimento da ARPA nos sistemas Control e Vimbo, de forma que cada conversa pertença a um usuário, de uma empresa, dentro de um sistema, e que o atendimento saiba de quem se trata sem perguntar. 

Para: equipes de desenvolvimento Control e Vimbo Versão 1.0 · 25/09/2026 

**Visão geral** 

O widget é o chat do Canal Aberto da ARPA no Bitrix24, colocado dentro das telas do 

Control e do Vimbo. Ele é o mesmo chat usado em sites. O que muda é que o sistema 

informa ao chat quem é o usuário: empresa (CNPJ), ID do usuário, nome e de qual 

sistema ele está falando. 

Com isso, três coisas acontecem sem que o usuário precise digitar nada: 

O histórico acompanha o usuário. Ele abre o chat em outro computador e continua a mesma conversa. 

O atendente sabe com quem fala. Um cartão com sistema, CNPJ, usuário e nome aparece no início de cada atendimento. 

O assistente virtual identifica o cliente. Ele lê o CNPJ desse cartão, confere a assinatura e segue o atendimento já sabendo qual é a empresa. 

Divisão de responsabilidades 

A equipe de cada sistema calcula dois valores no servidor e cola um trecho de HTML na página, como descrito neste guia. A ARPA cuida do Canal Aberto, do assistente virtual e da leitura do cartão. 

**A identidade da conversa** 

Para o Bitrix24, cada conversa pertence a um visitante, e o visitante é reconhecido por 

um código chamado hash. É ele que decide se duas aberturas do chat são a mesma 

conversa ou conversas diferentes. 

`hash = md5( CNPJ | ID do usuário | Sistema | SEGREDO_HASH )` 

A regra é uma só: hash igual, mesma conversa; hash diferente, conversa nova. Como o 

hash é calculado a partir dos três primeiros campos, basta um deles mudar para nascer 

outra conversa, sem ligação com a anterior. 

O quarto componente, o `SEGREDO_HASH` , não identifica ninguém. Ele existe para que 

ninguém de fora consiga calcular o hash de outra pessoa (veja Segurança).  
**Cenários** 

O que acontece em cada combinação. Os cenários 1 e 2 foram testados na prática, no Bitrix24, em 25/09/2026. O 3 usa o mesmo mecanismo do 2\. 

\# CNPJ USUÁRIO SISTEMA ONDE RESULTADO 

1 igual igual igual outro computador ou navegador 

Mesma conversa 

histórico completo nos dois lugares 

2 igual outro igual qualquer Conversa nova cada usuário tem a sua 

3 igual igual outro qualquer Conversa nova o mesmo usuário no Control e no 

Vimbo tem duas conversas 

separadas 

4 qualquer, com o `SEGREDO_HASH` trocado   
qualquer Todas recomeçam 

o histórico antigo deixa de aparecer 

no widget 

Cenário 4: não troque o segredo sem necessidade 

Trocar o `SEGREDO_HASH` muda o hash de todos os usuários daquele sistema de uma vez. Para o Bitrix24, são todos visitantes novos. Troque apenas se houver suspeita de vazamento, e avise a ARPA antes. 

Conversas simultâneas. No cenário 1, se o mesmo usuário estiver com o sistema aberto em dois computadores, os dois widgets mostram a *mesma* conversa: o que um escreve, 

o outro também vê. É o comportamento esperado para usuários que compartilham um 

login. Se cada pessoa precisar da própria conversa, cada uma precisa do próprio ID de 

usuário. 

**Segurança** 

O código da página roda no navegador e qualquer pessoa pode inspecioná-lo. O 

endereço do widget é público. Por isso, nada que dê poder a um invasor pode ser 

calculado ou guardado na página. Tudo o que é sensível fica no servidor do sistema, e a 

página recebe apenas valores prontos.  
**Segredo do hash** 

O que é: um texto aleatório e longo, gerado uma única vez pela equipe de cada sistema. É um segredo diferente para o Control e para o Vimbo. 

Onde fica: só no servidor. A ARPA não precisa conhecê-lo. 

Protege: o histórico. Sem ele, ninguém calcula o hash de outro usuário. 

Chave de assinatura ARPA (confidencial)   
**Chave de assinatura ARPA** 

O que é: uma chave fornecida pela ARPA, igual para os dois sistemas. 

Onde fica: só no servidor, como variável de ambiente ou cofre de segredos. 

Protege: a identificação. O assistente só atende quando a assinatura confere com o CNPJ, o usuário e o sistema. 

`f51f29f13dae1f2fba015a6a488c617205569cd8b3cc176e5196eee0dc50b05c` 

Use exatamente como texto (64 caracteres). Guarde no servidor, nunca no HTML, no JavaScript da página ou no repositório. Atendimento sem assinatura, ou com assinatura inválida, é recusado pelo assistente. 

O hash é uma credencial. Quem tiver o hash de um usuário consegue abrir a conversa dele. Portanto: 

Entregue o hash apenas ao usuário já autenticado no sistema, dentro da página que ele está vendo. Não coloque hash nem assinatura em URLs, logs, ferramentas de analytics ou e-mails. 

Não calcule nada no navegador: nem o hash, nem a assinatura. 

O que alguém vê ao inspecionar a página: o próprio CNPJ, o próprio ID, o próprio nome, o próprio hash e a própria assinatura. Nada disso permite acessar a conversa de outra 

pessoa, nem se passar por outra empresa, porque os dois segredos nunca saem do 

servidor. 

**O que o atendente vê** 

No início de cada atendimento, o Bitrix24 publica no chat do atendente um cartão 

"Dados recebidos". O título da conversa mostra o nome do usuário e o sistema entre 

parênteses.  
João Silva (Control) Canal Aberto ARPA Conversa \#452 iniciada 

Dados recebidos: 

João Silva 

Sistema `Control` 

CNPJ `12345678000190` 

Usuário `4821` 

Nome `João Silva` 

Entrada `25/09/2026, 10:39:01` 

Assinatura `305af5ed540851c0…` 

Bom dia, minha nota não foi emitida. 

O cartão se repete a cada novo atendimento, mesmo que o usuário não recarregue a página. "Entrada" é o momento em que o usuário abriu a tela com o widget. O horário do atendimento fica registrado pelo próprio Bitrix24. 

**Contrato de dados** 

Os valores que o servidor entrega à página. Formato exato importa: o assistente recalcula a assinatura com os mesmos valores, e qualquer diferença (um ponto no CNPJ, uma letra minúscula no sistema) faz a assinatura não conferir.  
CAMPO FORMATO EXEMPLO NO CARTÃO 

`sistema Control` ou `Vimbo` , exatamente assim   
Control Sistema 

`cnpj` 14 dígitos, só números 12345678000190 CNPJ 

`usuario` ID do usuário no sistema, como texto   
4821 Usuário 

`nome` nome completo do usuário João Silva Nome e título da conversa 

`email` opcional joao@empresa.com.br vai para o cadastro no CRM 

`hash` md5 em hexadecimal minúsculo, 32 caracteres 

`assinatura` HMAC-SHA256 em hexadecimal minúsculo, 64 caracteres   
052a9408ed7e6462… não aparece 305af5ed540851c0… Assinatura 

`base      = cnpj + "|" + usuario + "|" + sistema` 

`hash      = md5( base + "|" + SEGREDO_HASH )` 

`assinatura = hmac_sha256( chave = CHAVE_ASSINATURA, mensagem = base )` 

Texto sempre em UTF-8. Resultados sempre em hexadecimal minúsculo. 

**Passo 1 · Servidor** 

1\. Gere o `SEGREDO_HASH` do seu sistema, uma única vez, e guarde no cofre de segredos: `openssl rand -hex 32` 

2\. Guarde a `CHAVE_ASSINATURA` fornecida pela ARPA no mesmo cofre. 

3\. Ao montar a página de um usuário autenticado, calcule o hash e a assinatura como abaixo e entregue os valores à página (Passo 2).  
`PHP`   
`$cnpj = preg_replace('/\D/', '', $empresa->cnpj); // só dígitos $usuarioId = (string) $usuario->id;` 

`$sistema = 'Control'; // ou 'Vimbo'` 

`$base = "$cnpj|$usuarioId|$sistema";` 

`$hash = md5("$base|" . getenv('SEGREDO_HASH'));` 

`$assinatura = hash_hmac('sha256', $base, getenv('CHAVE_ASSINATURA'));` 

`C#`   
`using System.Security.Cryptography;` 

`using System.Text;` 

`var cnpj = new string(empresa.Cnpj.Where(char.IsDigit).ToArray()); var usuarioId = usuario.Id.ToString();` 

`var sistema = "Control"; // ou "Vimbo"` 

`var baseStr = $"{cnpj}|{usuarioId}|{sistema}";` 

`var hash = Convert.ToHexString(` 

`MD5.HashData(Encoding.UTF8.GetBytes($"{baseStr}|` 

`{segredoHash}"))).ToLowerInvariant();` 

`using var hmac = new HMACSHA256(Encoding.UTF8.GetBytes(chaveAssinatura)); var assinatura = Convert.ToHexString(` 

`hmac.ComputeHash(Encoding.UTF8.GetBytes(baseStr))).ToLowerInvariant();` 

`const crypto = require('crypto');` 

`const cnpj = empresa.cnpj.replace(/\D/g, ''); const usuarioId = String(usuario.id);` 

`const sistema = 'Control'; // ou 'Vimbo'` 

``const base = `${cnpj}|${usuarioId}|${sistema}`; const hash =``   
`Node.js`

``crypto.createHash('md5').update(`${base}|${process.env.SEGREDO_HASH}`).digest('he x');`` 

`const assinatura = crypto.createHmac('sha256',` 

`process.env.CHAVE_ASSINATURA).update(base).digest('hex');` 

**Passo 2 · Página** 

Cole o trecho abaixo nas telas em que o chat deve aparecer, de preferência antes de 

`</body>` . O servidor substitui a linha marcada pelo objeto com os valores do usuário, 

gerado com codificação JSON ( `json_encode` , `JsonSerializer` , 

`JSON.stringify` ). Assim, nomes com aspas ou acentos não quebram a página. 

`<!-- Widget de atendimento ARPA · v1.0 --> <script>`   
`HTML`

`//` ⚠️ `Linha gerada pelo SERVIDOR, com codificação JSON. Exemplo em PHP: // window.ARPA_ATENDIMENTO = <?= json_encode($atendimento) ?>; window.ARPA_ATENDIMENTO = {` 

`"sistema": "Control",` 

`"cnpj": "12345678000190",` 

`"usuario": "4821",` 

`"nome": "João Silva",` 

`"email": "joao@empresa.com.br",` 

`"hash": "052a9408ed7e64628de4576b6c1fe453",` 

`"assinatura":` 

`"305af5ed540851c007351a637985d1490a892d14eeb5a55a2f0eccd34abbcb29" };` 

`</script>` 

`<script>` 

`// Precisa estar ANTES do carregador do widget (bloco seguinte). window.addEventListener('onBitrixLiveChat', function (event) { var widget = event.detail.widget;` 

`var a = window.ARPA_ATENDIMENTO;` 

`if (!a || !a.hash) return; // sem usuário identificado, o chat abre anônimo` 

`var registro = { hash: a.hash, name: a.nome, lastName: '(' + a.sistema + ')' };` 

`if (a.email) registro.email = a.email;` 

`widget.setUserRegisterData(registro);` 

`// Os nomes dos campos (NAME) são lidos pelo assistente: não traduza nem renomeie.` 

`widget.setCustomData([` 

`{ USER: { NAME: a.nome } },` 

`{ GRID: [` 

`{ NAME: 'Sistema', VALUE: a.sistema, DISPLAY: 'LINE' }, { NAME: 'CNPJ', VALUE: a.cnpj, DISPLAY: 'LINE' }, { NAME: 'Usuário', VALUE: a.usuario, DISPLAY: 'LINE' }, { NAME: 'Nome', VALUE: a.nome, DISPLAY: 'LINE' }, { NAME: 'Entrada', VALUE: new Date().toLocaleString('pt-BR'), DISPLAY:` 

`'LINE' },` 

`{ NAME: 'Assinatura', VALUE: a.assinatura, DISPLAY: 'LINE' }` 

`] }` 

`]);` 

`});` 

`</script>` 

`<!-- Carregador oficial do widget ARPA (não alterar) -->` 

`<script>`   
`(function(w,d,u){` 

`var s=d.createElement('script');s.async=true;s.src=u+'?'+` 

`(Date.now()/60000|0);` 

`var h=d.getElementsByTagName('script')[0];h.parentNode.insertBefore(s,h); })` 

`(window,document,'https://cdn.bitrix24.com.br/b19913083/crm/site_button/loader_7_ y7l8t9.js');` 

`</script>`

Três regras do trecho 

1\. O bloco com `onBitrixLiveChat` precisa vir antes do carregador. 2\. Os nomes `Sistema` , `CNPJ` , `Usuário` , `Nome` , `Entrada` e `Assinatura` são o contrato com o assistente. 3\. Não carregue o widget duas vezes na mesma tela. 

**Passo 3 · Valores de teste** 

Rode sua implementação com estas entradas e compare os resultados. Se bater, o 

cálculo está certo. O segredo do hash abaixo é apenas para este teste. Em produção, 

use o seu. 

ENTRADA RESULTADO ESPERADO 

cnpj 

`12345678000190` usuario `4821` sistema `Control` SEGREDO\_HASH `SEGREDO-DE` 

`EXEMPLO` 

mesma entrada, sistema `Vimbo` 

mesma entrada, usuario `5230` , sistema `Control`   
hash `052a9408ed7e64628de4576b6c1fe453` 

assinatura 

`305af5ed540851c007351a637985d1490a892d14eeb5a55a2f0eccd34abbcb29` 

hash `0d751b9758da405bd45da2dd11de06e3` 

assinatura 

`8597a658322334925b2154ad9510a5853c3f1809ab529e99ca9427e24f309f7c` hash `f3d7cb3d3a7aae5628758f45cfb0c3a4` 

**Checklist de homologação** 

☐ Os três valores de teste batem com a implementação do servidor. ☐ O código-fonte da página não contém `SEGREDO_HASH` nem `CHAVE_ASSINATURA` .   
☐ Ao abrir o chat e escrever, o atendente vê o cartão "Dados recebidos" com os seis campos. ☐ O título da conversa mostra "Nome (Sistema)". 

☐ O mesmo usuário, em outro computador, vê o histórico anterior (cenário 1). 

☐ Outro usuário da mesma empresa abre uma conversa vazia (cenário 2). 

☐ O mesmo usuário no outro sistema abre uma conversa separada (cenário 3). 

☐ Depois que o atendente encerra o atendimento, uma nova mensagem, sem recarregar a página, gera um novo cartão. ☐ O assistente virtual responde. Se recusar, confira o formato do CNPJ e do sistema no contrato. 

Dúvidas sobre o Canal Aberto, o cartão ou a chave de assinatura: equipe ARPA. Dúvidas sobre autenticação e sessão do usuário: equipe do respectivo sistema.