# Zelinqa MCP

Adaptateur MCP officiel pour mener une conversation guidée par les objectifs.
Le SDK Python `zelinqa` est une dépendance. Voir [le guide complet](README.md)
et [les prérequis de publication](RELEASING.md).

Le modèle manipule le texte des questions, les réponses, les libellés des choix et
un nom de conversation. `zelinqa_adjust` utilise aussi les identifiants métier
configurés des dimensions et informations, que liste `zelinqa_describe`. Le SDK gère les identifiants de session,
de question et de décision ainsi que la version de l'état.

| Outil | Fonction |
|---|---|
| `zelinqa_start` | Démarrer ou retrouver une conversation nommée et sa première question ou la question en attente ; attributs du visiteur facultatifs (`attributes`) |
| `zelinqa_next_question` | Envoyer la réponse et obtenir la suite ; sans réponse, réafficher la question en attente, ou en demander une s'il n'y en a pas, sans consommer de tour |
| `zelinqa_adjust` | Transmettre un résumé de contexte (`summary`), des données confirmées, des attributs du visiteur ou des statuts sans consommer de tour ; renvoie la question à poser |
| `zelinqa_describe` | Lister les attributs du visiteur et leurs valeurs, les dimensions et les informations du projet ; lecture seule, scope `configuration:read` requis |
| `zelinqa_status` | Relire la progression, les attributs du visiteur déjà connus et la question en attente |
| `zelinqa_feedback` | Enregistrer le résultat métier observé |
| `zelinqa_forget` | Libérer la mémoire locale, sans supprimer les données serveur |
| `zelinqa_add_context` | Obsolète : utiliser `zelinqa_adjust` avec `summary` ; retiré en 2.0 |

La boucle utilise huit outils métier : `zelinqa_start` renvoie directement la
première question. La poser, attendre la réponse, puis appeler
`zelinqa_next_question` avec les mots de la personne ou les libellés exacts des
choix. Répéter jusqu'à l'arrêt ou l'atteinte de l'objectif, puis déclarer le vrai
résultat avec `zelinqa_feedback`. Réutiliser un nom ne crée pas une autre session.

Une question ouverte exige `user_text`, sauf `outcome: refused` ou
`outcome: asked_no_answer`. Les questions fermées et semi-ouvertes acceptent
`choice_labels` ; `free_text` peut compléter un choix semi-ouvert.
Sans champ de réponse, la question en attente est réaffichée ; s'il n'y en a pas et que
la conversation est active, une question est demandée. Une réponse invalide
rejetée localement peut être corrigée sans resynchronisation ni appel API.

Une fois disponible sur PyPI : `uvx zelinqa-mcp`. Depuis les sources :
`uv run zelinqa-mcp`. Configurer la clé runtime dans `ZELINQA_API_KEY` côté hôte,
jamais dans la conversation. Les exemples de configuration sont dans `examples/`.

Le transport est **stdio uniquement**, isolé par hôte/utilisateur de confiance.
Si le système connaît déjà une réponse, `zelinqa_adjust` accepte une donnée
(`id` et `value`, ou `operation: unset | not_applicable`), une dimension
(`id`, `status: achieved | not_achieved | excluded`) ou l'objectif
(`achieved | not_achieved`). Utiliser les identifiants métier configurés, jamais
des valeurs inventées. Une erreur de conflit exige `zelinqa_status` avant de réessayer.

Si le système connaît déjà un attribut du visiteur, par exemple le type de
client lu dans le CRM, `zelinqa_start` et `zelinqa_adjust` l'acceptent dans
`attributes` (`{"Type de client": "Professionnel"}`) : la question reliée n'est
jamais posée, et seules les questions classées sous cette valeur, ou posées à
tous, peuvent sortir.
`attribute_unknown` ou `attribute_value_unknown` signalent un attribut ou un
choix absent du projet ; rien n'est appliqué.

Une information utile dite hors d'une question passe par `zelinqa_adjust` dans
`summary`. `zelinqa_adjust` peut remplacer la question en attente, par exemple quand
l'information qu'elle demandait est désormais connue : toujours poser la question
renvoyée. Si la personne corrige une réponse après un arrêt `no_question_available`,
transmettre la correction avec `zelinqa_adjust` : elle peut rouvrir la conversation, et
la question suivante est renvoyée. Si la personne a déjà répondu à une question remplacée,
transmettre cette réponse dans `summary` de `zelinqa_adjust`, pas avec
`zelinqa_next_question`.
Le serveur conserve au maximum 128 conversations locales. Après redémarrage, l'hôte
doit fournir `ZELINQA_SESSION_ID` et `ZELINQA_CONVERSATION` pour reprendre une session.
Il ne faut pas envoyer deux réponses simultanément pour la même conversation.
Après erreur ou interruption : `zelinqa_status`, puis vérifier où reprendre, sans
réenvoyer aveuglément. Si l'erreur dit que la mise à jour a été appliquée (« the update
was applied »), ne pas la renvoyer. À `max_turns`, la réponse porte `action: "stop"` et
`stop_reason: "max_turns_reached"`, et les appels suivants renvoient le même arrêt.
Une limite de tours atteinte ne signifie pas un objectif atteint.

Le même guide sert d'instructions au serveur et de ressource `zelinqa://guide`.
Un seul prompt, sans argument : `zelinqa_integration_check`. Leur lecture n'appelle pas l'API.
Le [skill Zelinqa](skills/zelinqa/SKILL.md) est fourni pour les agents compatibles.

Le mode `--advanced` conserve les six outils techniques avec identifiants explicites.
La gestion de configuration reste dans le SDK, avec ses permissions séparées.
