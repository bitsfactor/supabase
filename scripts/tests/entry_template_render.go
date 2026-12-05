// 入口演练用:用 confd 同款的 Go 模板引擎渲染真实入口模板,模板里的判断(本机成员不带备用、其余带备用等)被真正执行。
// 只实现模板用到的 confd 函数(getenv / gets / json / base / split / map),语义照 confd 0.16。
// 用法:go run entry_template_render.go <模板路径> <成员 JSON:{"名字": {"conn_url": ..., "api_url": ...}}>;
// 启动参数取自环境变量,与入口容器相同。
package main

import (
	"encoding/json"
	"fmt"
	"os"
	"path"
	"sort"
	"strings"
	"text/template"
)

type keyValue struct{ Key, Value string }

func main() {
	if len(os.Args) != 3 {
		fmt.Fprintln(os.Stderr, "usage: entry_template_render <template> <members-json>")
		os.Exit(2)
	}
	source, err := os.ReadFile(os.Args[1])
	if err != nil {
		panic(err)
	}
	var members map[string]map[string]string
	if err := json.Unmarshal([]byte(os.Args[2]), &members); err != nil {
		panic(err)
	}
	pairs := make([]keyValue, 0, len(members))
	for name, member := range members {
		value, _ := json.Marshal(member)
		pairs = append(pairs, keyValue{"/members/" + name, string(value)})
	}
	sort.Slice(pairs, func(i, j int) bool { return pairs[i].Key < pairs[j].Key })
	functions := template.FuncMap{
		"getenv": func(key string, fallback ...string) string {
			if value := os.Getenv(key); value != "" || len(fallback) == 0 {
				return value
			}
			return fallback[0]
		},
		"gets": func(pattern string) ([]keyValue, error) {
			var matched []keyValue
			for _, pair := range pairs {
				ok, err := path.Match(pattern, pair.Key)
				if err != nil {
					return nil, err
				}
				if ok {
					matched = append(matched, pair)
				}
			}
			return matched, nil
		},
		"json": func(data string) (map[string]interface{}, error) {
			var value map[string]interface{}
			return value, json.Unmarshal([]byte(data), &value)
		},
		"base":  path.Base,
		"split": strings.Split,
		"map": func(values ...interface{}) (map[string]interface{}, error) {
			if len(values)%2 != 0 {
				return nil, fmt.Errorf("map: odd number of arguments")
			}
			created := make(map[string]interface{}, len(values)/2)
			for index := 0; index < len(values); index += 2 {
				key, ok := values[index].(string)
				if !ok {
					return nil, fmt.Errorf("map: keys must be strings")
				}
				created[key] = values[index+1]
			}
			return created, nil
		},
	}
	parsed := template.Must(template.New("haproxy").Funcs(functions).Parse(string(source)))
	if err := parsed.Execute(os.Stdout, nil); err != nil {
		panic(err)
	}
}
